"""Core multi-project collaboration engine for dual-agent-collab (Antigravity + Codex + DSH)."""

from __future__ import annotations

import ctypes
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_CODEX_GLOBS = [
    str(Path.home() / "AppData" / "Local" / "OpenAI" / "Codex" / "bin" / "*" / "codex.exe"),
]
DEFAULT_VSCODE_CODEX_GLOBS = [
    str(Path.home() / ".vscode" / "extensions" / "openai.chatgpt-*" / "bin" / "windows-x86_64" / "codex.exe"),
]
DEFAULT_DSH_BIN_JS = os.environ.get("DUAL_COLLAB_DSH_BIN", "").strip()
DEFAULT_DSH_HOME = os.environ.get("DSH_HOME", "").strip() or str(Path.home() / ".dsh")
DEFAULT_DSH_NODE_EXE = os.environ.get("NODE_EXE", "").strip()
DEFAULT_NODE_EXE = shutil.which("node") or ""
DEFAULT_PYTHON_EXE = sys.executable

VALID_AGENTS = ("agy", "codex")
TERMINAL_PHASES = ("DONE", "DEADLOCKED")
QUOTA_BACKOFF_SCHEDULE = (180, 300, 600, 900, 1800)
QUOTA_ERROR_PATTERN = re.compile(
    r"(?:quota|rate[\s._-]?limit|429|resource[\s._-]?exhausted|too\s+many\s+requests|"
    r"usage[\s._-]?limit|insufficient[\s._-]?quota|credit\s+balance|model\s+capacity|"
    r"exceeded\s+your\s+current\s+quota|try\s+again\s+in|resets?\s+(?:at|in)|"
    r"额度不足|额度耗尽|配额不足|限流)",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def get_collab_home() -> Path:
    override = os.environ.get("DUAL_COLLAB_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".dual_collab").resolve()


def ensure_home_dirs(home: Optional[Path] = None) -> Path:
    root = home or get_collab_home()
    root.mkdir(parents=True, exist_ok=True)
    (root / "projects").mkdir(parents=True, exist_ok=True)
    (root / "runtime").mkdir(parents=True, exist_ok=True)
    return root


def normalize_project_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(path))))


def compute_project_key(project_dir: str) -> str:
    norm = normalize_project_path(project_dir)
    base = Path(os.path.abspath(os.path.expanduser(project_dir))).name or "root"
    slug = re.sub(r"[^a-z0-9_-]+", "-", base.lower()).strip("-_")[:32] or "proj"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


class FileLock:
    """Cross-platform lockfile guard using msvcrt on Windows and fcntl on POSIX."""

    def __init__(self, lock_path: Path, timeout: float = 15.0):
        self.lock_path = Path(lock_path)
        self.timeout = timeout
        self._fh: Optional[Any] = None

    def __enter__(self) -> "FileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+b")
        self._fh.seek(0, os.SEEK_END)
        if self._fh.tell() == 0:
            self._fh.write(b"0")
            self._fh.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    try:
                        self._fh.close()
                    finally:
                        self._fh = None
                    raise TimeoutError(f"Timed out waiting for lock: {self.lock_path}")
                time.sleep(0.05)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp_{path.name}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
    os.replace(tmp, path)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def append_jsonl(path: Path, item: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        fh.flush()


def is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_uint32(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def get_python_exe() -> str:
    if Path(sys.executable).exists():
        return sys.executable
    return shutil.which("python3") or shutil.which("python") or "python"


def find_codex_exe() -> Optional[str]:
    for env_key in ("DUAL_COLLAB_CODEX_EXE", "CODEX_CLI_PATH"):
        val = os.environ.get(env_key, "").strip()
        if val and Path(val).is_file():
            return val

    candidates: list[Path] = []
    for pattern in DEFAULT_CODEX_GLOBS + DEFAULT_VSCODE_CODEX_GLOBS:
        for hit in glob.glob(pattern):
            p = Path(hit)
            if p.is_file():
                candidates.append(p)
    if candidates:
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return str(candidates[0])

    which_hit = shutil.which("codex")
    if which_hit:
        return which_hit
    return None


def find_dsh_home() -> Optional[Path]:
    candidates: list[Path] = []
    env_home = os.environ.get("DSH_HOME", "").strip()
    if env_home:
        candidates.append(Path(env_home).expanduser())
    candidates.append(Path(DEFAULT_DSH_HOME))
    candidates.append(Path.home() / ".dsh")
    for cand in candidates:
        if (cand / ".credentials.yaml").is_file():
            return cand
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def find_dsh_node_exe() -> str:
    env_node = os.environ.get("NODE_EXE", "").strip()
    if env_node and Path(env_node).is_file():
        return env_node
    if DEFAULT_DSH_NODE_EXE and Path(DEFAULT_DSH_NODE_EXE).is_file():
        return DEFAULT_DSH_NODE_EXE
    which_node = shutil.which("node")
    if which_node:
        return which_node
    if DEFAULT_NODE_EXE and Path(DEFAULT_NODE_EXE).is_file():
        return DEFAULT_NODE_EXE
    return "node"


def find_dsh_command() -> Optional[list[str]]:
    node_exe = find_dsh_node_exe()
    override = os.environ.get("DUAL_COLLAB_DSH_BIN", "").strip()
    if override and Path(override).exists():
        if override.lower().endswith(".js"):
            return [node_exe, override, "--profile", "headless", "-"]
        return [override, "--profile", "headless", "-"]

    dsh_home = os.environ.get("DSH_HOME", "").strip()
    if dsh_home:
        cli_js = Path(dsh_home).expanduser().parent / "apps" / "cli" / "lib" / "bin.js"
        if cli_js.is_file():
            return [node_exe, str(cli_js), "--profile", "headless", "-"]

    if DEFAULT_DSH_BIN_JS and Path(DEFAULT_DSH_BIN_JS).is_file():
        return [node_exe, DEFAULT_DSH_BIN_JS, "--profile", "headless", "-"]

    which_dsh = shutil.which("dsh")
    if which_dsh:
        return [which_dsh, "--profile", "headless", "-"]
    return None


def build_dsh_env() -> dict[str, str]:
    """Build subprocess env for DSH headless, injecting DEEPSEEK_API_KEY in-memory without persisting secrets."""
    env = os.environ.copy()
    dsh_home = find_dsh_home()
    if dsh_home and not env.get("DSH_HOME"):
        env["DSH_HOME"] = str(dsh_home)

    if not env.get("DEEPSEEK_API_KEY"):
        cred_candidates: list[Path] = []
        if dsh_home:
            cred_candidates.append(dsh_home / ".credentials.yaml")
        cred_candidates.append(Path(DEFAULT_DSH_HOME) / ".credentials.yaml")
        cred_candidates.append(Path.home() / ".dsh" / ".credentials.yaml")
        for cred_file in cred_candidates:
            if not cred_file.is_file():
                continue
            try:
                text = cred_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = re.search(r'^\s*DEEPSEEK_API_KEY\s*:\s*["\']?([^\s"\'#]+)["\']?\s*$', text, re.M)
            if m and m.group(1):
                env["DEEPSEEK_API_KEY"] = m.group(1)
                break
    return env


def is_quota_error_text(text: str) -> bool:
    if not text:
        return False
    return bool(QUOTA_ERROR_PATTERN.search(text))


def parse_retry_after_sec(text: str, default_sec: int = 180) -> tuple[int, Optional[str]]:
    if not text:
        return default_sec, None

    m_epoch = re.search(r'resets?_at["\']?\s*[:=]\s*(\d{10})', text, re.IGNORECASE)
    if m_epoch:
        epoch = int(m_epoch.group(1))
        delta = max(15, epoch - int(time.time()) + 15)
        reset_iso = datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")
        return min(delta, 86400), reset_iso

    m_hm = re.search(r'(\d+)\s*h(?:ours?)?\s*(\d+)\s*m(?:in(?:utes?)?)?', text, re.IGNORECASE)
    if m_hm:
        secs = int(m_hm.group(1)) * 3600 + int(m_hm.group(2)) * 60
        secs = max(1, min(secs, 86400))
        reset_iso = datetime.fromtimestamp(time.time() + secs, tz=timezone.utc).isoformat(timespec="seconds")
        return secs, reset_iso

    m_ra = re.search(r'retry[\s._-]?after["\':\s=]+(\d+)', text, re.IGNORECASE)
    if m_ra:
        secs = max(1, min(int(m_ra.group(1)), 86400))
        reset_iso = datetime.fromtimestamp(time.time() + secs, tz=timezone.utc).isoformat(timespec="seconds")
        return secs, reset_iso

    m_in = re.search(r'(?:try\s+again|resets?)\s+in\s+(\d+)\s*(s|sec|seconds|m|min|minutes|h|hr|hours)', text, re.IGNORECASE)
    if m_in:
        val = int(m_in.group(1))
        unit = m_in.group(2).lower()
        mult = 3600 if unit.startswith("h") else (60 if unit.startswith("m") else 1)
        secs = max(1, min(val * mult, 86400))
        reset_iso = datetime.fromtimestamp(time.time() + secs, tz=timezone.utc).isoformat(timespec="seconds")
        return secs, reset_iso

    m_at = re.search(r'(?:try\s+again|resets?)\s+at\s+(\d{1,2}):(\d{2})(?:\s*(AM|PM))?', text, re.IGNORECASE)
    if m_at:
        hour = int(m_at.group(1))
        minute = int(m_at.group(2))
        ampm = (m_at.group(3) or "").upper()
        if ampm == "PM" and hour < 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            now_local = datetime.now().astimezone()
            target_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if (target_local - now_local).total_seconds() < -60:
                target_local = target_local + timedelta(days=1)
            delta = max(15, int((target_local - now_local).total_seconds()) + 30)
            delta = min(delta, 86400)
            return delta, target_local.astimezone(timezone.utc).isoformat(timespec="seconds")

    return default_sec, None


def _runtime_file(home: Optional[Path] = None) -> Path:
    root = ensure_home_dirs(home)
    return root / "runtime" / "agy_server.json"


def _registry_file(home: Optional[Path] = None) -> Path:
    root = ensure_home_dirs(home)
    return root / "registry.json"


def _project_root(project_dir: str, home: Optional[Path] = None) -> Path:
    root = ensure_home_dirs(home)
    return root / "projects" / compute_project_key(project_dir)


def _ensure_project_exists(project_dir: str, home: Optional[Path] = None) -> Path:
    pdir = _project_root(project_dir, home)
    if not (pdir / "state.json").exists():
        raise FileNotFoundError(
            f"Project not initialized in dual-agent-collab: {os.path.abspath(project_dir)} (key={compute_project_key(project_dir)})"
        )
    return pdir


def refresh_agy_runtime_from_env(
    workspace_paths: Optional[list[str]] = None,
    conversation_id: Optional[str] = None,
) -> dict[str, Any]:
    """Persist live Antigravity LS endpoint and workspace/project bindings into private runtime json."""
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    env_conv_id = conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    if not any([ls_addr, csrf, proj_id, env_conv_id, workspace_paths]):
        return {}

    home = ensure_home_dirs()
    rt_path = _runtime_file(home)
    with FileLock(home / "runtime" / ".runtime.lock"):
        data = read_json(rt_path, default={}) or {}
        if ls_addr:
            data["ls_address"] = ls_addr
        if csrf:
            data["csrf_token"] = csrf
        if proj_id:
            data["project_id"] = proj_id
        if env_conv_id:
            data["conversation_id"] = env_conv_id
        data["updated_at"] = utc_now_iso()

        by_ws = data.setdefault("by_workspace", {})
        for ws in workspace_paths or []:
            if not ws:
                continue
            norm = normalize_project_path(ws)
            entry = by_ws.get(norm, {})
            if proj_id:
                entry["project_id"] = proj_id
            if env_conv_id:
                entry["conversation_id"] = env_conv_id
            entry["raw_path"] = os.path.abspath(ws)
            entry["updated_at"] = utc_now_iso()
            by_ws[norm] = entry

        atomic_write_json(rt_path, data)
        # Never expose csrf_token in return payload unless read directly by wake_peer
        safe_copy = {k: v for k, v in data.items() if k != "csrf_token"}
        safe_copy["has_csrf_token"] = bool(data.get("csrf_token"))
        return safe_copy


def _other_agent(agent: str) -> str:
    return "codex" if agent == "agy" else "agy"


def _resolve_target(sender: str, target: Optional[str]) -> str:
    if target in ("agy", "codex", "all", "user"):
        return target
    if sender in VALID_AGENTS:
        return _other_agent(sender)
    return "all"


def _render_initial_plan(task: str, architect: str, reviewer: str, executor: str) -> str:
    return (
        "# Dual-Agent Collaboration Plan\n\n"
        f"- **Task**: {task}\n"
        f"- **Architect**: `{architect}`\n"
        f"- **Reviewer**: `{reviewer}`\n"
        f"- **Executor**: `{executor}`\n\n"
        "## Approach\n\n"
        "_Pending initial architecture/plan draft from Architect._\n"
    )


def _update_registry(
    project_dir: str,
    project_key: str,
    state: dict[str, Any],
    home: Optional[Path] = None,
) -> None:
    root = ensure_home_dirs(home)
    reg_path = _registry_file(root)
    with FileLock(root / ".registry.lock"):
        reg = read_json(reg_path, default={}) or {}
        reg[project_key] = {
            "project_key": project_key,
            "project_dir": os.path.abspath(project_dir),
            "norm_path": normalize_project_path(project_dir),
            "task": state.get("task", ""),
            "phase": state.get("phase", ""),
            "roles": state.get("roles", {}),
            "updated_at": state.get("updated_at", utc_now_iso()),
        }
        atomic_write_json(reg_path, reg)


def _build_invite_prompt(project_dir: str, state: dict[str, Any]) -> str:
    abs_dir = os.path.abspath(project_dir)
    roles = state["roles"]
    return (
        f"请加入双 Agent 协作项目 `{abs_dir}`（project_key: `{state['project_key']}`）。\n"
        f"当前任务：{state['task']}\n"
        f"角色分工：architect={roles['architect']}，reviewer={roles['reviewer']}，executor={roles['executor']}。\n"
        f"请先使用 `dual-agent-collab` workflow（`collab_join_project` 工具，或运行 "
        f"`python ~/.dual_collab/collab.py join --project \"{abs_dir}\" --agent codex`），"
        f"读取 `plan.md` 与 `board.jsonl` 后按当前阶段（`{state['phase']}`）开始工作。"
    )


def init_project(
    project_dir: str,
    task: str,
    architect: str = "codex",
    reviewer: str = "agy",
    executor: str = "codex",
    max_rounds: int = 5,
    auto_execute: bool = True,
    init_by: str = "agy",
    force: bool = False,
) -> dict[str, Any]:
    for role_name, role_val in (("architect", architect), ("reviewer", reviewer), ("executor", executor)):
        if role_val not in VALID_AGENTS:
            raise ValueError(f"Invalid {role_name}: {role_val}. Expected one of {VALID_AGENTS}.")
    if init_by not in VALID_AGENTS:
        raise ValueError(f"Invalid init_by: {init_by}.")

    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    Path(abs_dir).mkdir(parents=True, exist_ok=True)
    refresh_agy_runtime_from_env([abs_dir])

    home = ensure_home_dirs()
    key = compute_project_key(abs_dir)
    pdir = home / "projects" / key
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "plan_history").mkdir(parents=True, exist_ok=True)
    (pdir / "assistant").mkdir(parents=True, exist_ok=True)
    (pdir / "logs").mkdir(parents=True, exist_ok=True)

    lock_path = pdir / ".lock"
    with FileLock(lock_path):
        state_path = pdir / "state.json"
        board_path = pdir / "board.jsonl"
        plan_path = pdir / "plan.md"

        existing = read_json(state_path)
        if existing and not force:
            # Update task/roles if re-initialized without wiping history
            existing["task"] = task or existing.get("task", "")
            existing["roles"] = {"architect": architect, "reviewer": reviewer, "executor": executor}
            existing["max_rounds"] = int(max_rounds)
            existing["auto_execute"] = bool(auto_execute)
            if init_by == "agy":
                conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
                proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
                if conv_id:
                    existing.setdefault("bindings", {})["agy_conversation_id"] = conv_id
                if proj_id:
                    existing.setdefault("bindings", {})["agy_project_id"] = proj_id
            seq = int(existing.get("last_seq", 0)) + 1
            existing["last_seq"] = seq
            existing["updated_at"] = utc_now_iso()
            state = existing
            entry = {
                "seq": seq,
                "ts": existing["updated_at"],
                "sender": init_by,
                "target": _other_agent(init_by),
                "action": "INIT",
                "summary": f"Re-initialized / updated workflow task: {state['task']}",
                "details": json.dumps(state["roles"], ensure_ascii=False),
                "artifacts": [],
                "phase_after": state["phase"],
            }
            append_jsonl(board_path, entry)
            atomic_write_json(state_path, state)
        else:
            now = utc_now_iso()
            agy_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() if init_by == "agy" else ""
            agy_proj = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip() if init_by == "agy" else ""
            codex_tid = os.environ.get("CODEX_THREAD_ID", "").strip() if init_by == "codex" else ""
            state = {
                "project_key": key,
                "project_dir": abs_dir,
                "norm_path": normalize_project_path(abs_dir),
                "task": task,
                "roles": {"architect": architect, "reviewer": reviewer, "executor": executor},
                "phase": "DRAFTING",
                "prev_phase": None,
                "round": 0,
                "max_rounds": int(max_rounds),
                "auto_execute": bool(auto_execute),
                "paused": False,
                "write_owner": None,
                "next_actor": architect,
                "plan_version": 1,
                "last_seq": 1,
                "bindings": {
                    "agy_conversation_id": agy_conv or None,
                    "agy_project_id": agy_proj or None,
                    "codex_thread_id": codex_tid or None,
                },
                "watchers": {"agy": None, "codex": None},
                "assistant_jobs": {},
                "quota_wait": None,
                "created_at": now,
                "updated_at": now,
            }
            plan_text = _render_initial_plan(task, architect, reviewer, executor)
            atomic_write_text(plan_path, plan_text)
            atomic_write_text(pdir / "plan_history" / "v1.md", plan_text)
            entry = {
                "seq": 1,
                "ts": now,
                "sender": init_by,
                "target": _other_agent(init_by),
                "action": "INIT",
                "summary": f"Initialized project workflow: {task}",
                "details": json.dumps(state["roles"], ensure_ascii=False),
                "artifacts": [],
                "phase_after": "DRAFTING",
            }
            if force and board_path.exists():
                board_path.unlink()
            append_jsonl(board_path, entry)
            atomic_write_json(state_path, state)

    _update_registry(abs_dir, key, state, home)
    return {
        "ok": True,
        "state": state,
        "plan_path": str(pdir / "plan.md"),
        "board_path": str(pdir / "board.jsonl"),
        "invite_prompt": _build_invite_prompt(abs_dir, state),
    }


def join_project(
    project_dir: str,
    agent: str,
    session_id: Optional[str] = None,
    project_id: Optional[str] = None,
    wake_peer_on_join: bool = False,
    note: str = "",
) -> dict[str, Any]:
    if agent not in VALID_AGENTS:
        raise ValueError(f"Invalid agent: {agent}")
    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    refresh_agy_runtime_from_env([abs_dir], conversation_id=session_id if agent == "agy" else None)

    pdir = _ensure_project_exists(abs_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        bindings = state.setdefault("bindings", {})
        if agent == "agy":
            conv = session_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
            pid = project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
            if conv:
                bindings["agy_conversation_id"] = conv
            if pid:
                bindings["agy_project_id"] = pid
        else:
            tid = session_id or os.environ.get("CODEX_THREAD_ID", "").strip()
            if tid:
                bindings["codex_thread_id"] = tid

        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = utc_now_iso()
        peer = _other_agent(agent)
        entry = {
            "seq": seq,
            "ts": state["updated_at"],
            "sender": agent,
            "target": peer,
            "action": "JOIN",
            "summary": note or f"{agent} joined project {state['project_key']}",
            "details": json.dumps({"bindings": bindings}, ensure_ascii=False),
            "artifacts": [],
            "phase_after": state["phase"],
        }
        append_jsonl(pdir / "board.jsonl", entry)
        atomic_write_json(state_path, state)
        _write_signal_file(pdir, peer, seq, agent, entry["summary"], action="JOIN")

    _update_registry(abs_dir, state["project_key"], state)
    wake_res = None
    if wake_peer_on_join and not state.get("paused"):
        wake_res = wake_peer(
            abs_dir,
            peer,
            prompt=f"[{agent} 已加入协作项目 {state['project_key']}] 请读取最新状态与计划并继续协同。",
            trigger_seq=seq,
        )
    return {
        "ok": True,
        "state": get_status(abs_dir),
        "plan": read_plan(abs_dir),
        "recent_board": read_board(abs_dir, after_seq=max(0, seq - 10), limit=10),
        "wake_result": wake_res,
    }


def set_roles(
    project_dir: str,
    architect: Optional[str] = None,
    reviewer: Optional[str] = None,
    executor: Optional[str] = None,
    max_rounds: Optional[int] = None,
    by: str = "agy",
) -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        roles = state["roles"]
        if architect:
            if architect not in VALID_AGENTS:
                raise ValueError(f"Invalid architect: {architect}")
            roles["architect"] = architect
        if reviewer:
            if reviewer not in VALID_AGENTS:
                raise ValueError(f"Invalid reviewer: {reviewer}")
            roles["reviewer"] = reviewer
        if executor:
            if executor not in VALID_AGENTS:
                raise ValueError(f"Invalid executor: {executor}")
            roles["executor"] = executor
        if max_rounds is not None:
            state["max_rounds"] = int(max_rounds)

        if state["phase"] == "EXECUTING":
            state["write_owner"] = roles["executor"]
            state["next_actor"] = roles["executor"]
        elif state["phase"] in ("CHALLENGING", "VERIFYING"):
            state["next_actor"] = roles["reviewer"]
        elif state["phase"] in ("DRAFTING", "REVISING"):
            state["next_actor"] = roles["architect"]

        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = utc_now_iso()
        entry = {
            "seq": seq,
            "ts": state["updated_at"],
            "sender": by,
            "target": "all",
            "action": "ROLES_UPDATED",
            "summary": f"Updated roles: {roles}",
            "details": "",
            "artifacts": [],
            "phase_after": state["phase"],
        }
        append_jsonl(pdir / "board.jsonl", entry)
        atomic_write_json(state_path, state)
    _update_registry(project_dir, state["project_key"], state)
    return {"ok": True, "state": state}


def _enrich_watcher_state(state: dict[str, Any]) -> dict[str, Any]:
    out = dict(state)
    watchers = out.get("watchers") or {}
    agy_w = watchers.get("agy")
    codex_w = watchers.get("codex")
    out["agy_watcher_alive"] = bool(agy_w and is_pid_alive(agy_w.get("pid")))
    out["codex_watcher_alive"] = bool(codex_w and is_pid_alive(codex_w.get("pid")))
    return out


def list_projects() -> list[dict[str, Any]]:
    home = ensure_home_dirs()
    reg = read_json(_registry_file(home), default={}) or {}
    results: list[dict[str, Any]] = []
    for key, meta in sorted(reg.items()):
        pdir = home / "projects" / key
        st = read_json(pdir / "state.json")
        if not st:
            continue
        enriched = _enrich_watcher_state(st)
        jobs = st.get("assistant_jobs") or {}
        running_jobs = sum(1 for j in jobs.values() if j.get("status") == "running")
        results.append(
            {
                "project_key": key,
                "project_dir": st.get("project_dir", meta.get("project_dir")),
                "task": st.get("task", ""),
                "phase": st.get("phase"),
                "round": st.get("round"),
                "max_rounds": st.get("max_rounds"),
                "write_owner": st.get("write_owner"),
                "next_actor": st.get("next_actor"),
                "paused": st.get("paused", False),
                "roles": st.get("roles"),
                "bindings": st.get("bindings"),
                "agy_watcher_alive": enriched["agy_watcher_alive"],
                "codex_watcher_alive": enriched["codex_watcher_alive"],
                "assistant_running_jobs": running_jobs,
                "last_seq": st.get("last_seq", 0),
                "updated_at": st.get("updated_at"),
            }
        )
    return results


def read_board(project_dir: str, after_seq: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    pdir = _ensure_project_exists(project_dir)
    board_path = pdir / "board.jsonl"
    if not board_path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with open(board_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if int(obj.get("seq", 0)) > int(after_seq):
                entries.append(obj)
    if limit and len(entries) > limit:
        return entries[-limit:]
    return entries


def get_status(project_dir: str) -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    state = read_json(pdir / "state.json")
    enriched = _enrich_watcher_state(state)
    enriched["plan_path"] = str(pdir / "plan.md")
    enriched["board_path"] = str(pdir / "board.jsonl")
    last_seq = int(enriched.get("last_seq", 0))
    enriched["board_tail"] = read_board(project_dir, after_seq=max(0, last_seq - 5), limit=5)
    return enriched


def read_plan(project_dir: str) -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    state = read_json(pdir / "state.json")
    plan_path = pdir / "plan.md"
    content = plan_path.read_text(encoding="utf-8") if plan_path.exists() else ""
    return {
        "project_key": state["project_key"],
        "plan_version": state.get("plan_version", 0),
        "plan_path": str(plan_path),
        "content": content,
    }


def write_plan(project_dir: str, content: str, author: str, summary: str = "") -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        new_ver = int(state.get("plan_version", 0)) + 1
        plan_path = pdir / "plan.md"
        hist_path = pdir / "plan_history" / f"v{new_ver}.md"
        atomic_write_text(plan_path, content)
        atomic_write_text(hist_path, content)
        state["plan_version"] = new_ver
        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = utc_now_iso()
        entry = {
            "seq": seq,
            "ts": state["updated_at"],
            "sender": author,
            "target": _other_agent(author) if author in VALID_AGENTS else "all",
            "action": "PLAN_UPDATED",
            "summary": summary or f"Updated plan.md to v{new_ver}",
            "details": str(hist_path),
            "artifacts": [str(plan_path)],
            "phase_after": state["phase"],
        }
        append_jsonl(pdir / "board.jsonl", entry)
        atomic_write_json(state_path, state)
    _update_registry(project_dir, state["project_key"], state)
    return {"ok": True, "plan_version": new_ver, "plan_path": str(plan_path), "seq": seq}


def _write_signal_file(
    pdir: Path,
    target: str,
    seq: int,
    sender: str,
    prompt: str,
    action: str = "WAKE",
) -> None:
    targets = VALID_AGENTS if target == "all" else ((target,) if target in VALID_AGENTS else ())
    payload = {
        "seq": seq,
        "sender": sender,
        "target": target,
        "action": action,
        "prompt": prompt,
        "timestamp": utc_now_iso(),
        "epoch_ms": int(time.time() * 1000),
    }
    for t in targets:
        atomic_write_json(pdir / f"inbox_{t}.signal.json", payload)


def _apply_transition(state: dict[str, Any], sender: str, action: str) -> None:
    act = action.upper().strip()
    roles = state["roles"]
    architect = roles["architect"]
    reviewer = roles["reviewer"]
    executor = roles["executor"]

    if act == "PAUSE":
        if not state.get("paused"):
            state["prev_phase"] = state["phase"]
        state["paused"] = True
        state["phase"] = "PAUSED"
        state["write_owner"] = None
        state["next_actor"] = None
        return

    if act == "RESUME":
        if state.get("paused"):
            prev = state.get("prev_phase") or "DRAFTING"
            state["paused"] = False
            state["phase"] = prev
            state["prev_phase"] = None
            if prev == "EXECUTING":
                state["write_owner"] = executor
                state["next_actor"] = executor
            elif prev in ("CHALLENGING", "VERIFYING"):
                state["write_owner"] = None
                state["next_actor"] = reviewer
            elif prev in ("DRAFTING", "REVISING"):
                state["write_owner"] = None
                state["next_actor"] = architect
        return

    if state.get("paused"):
        return

    if act == "PROPOSE":
        state["phase"] = "CHALLENGING"
        state["write_owner"] = None
        state["next_actor"] = reviewer
    elif act in ("CHALLENGE", "REJECT"):
        state["round"] = int(state.get("round", 0)) + 1
        if state["round"] > int(state.get("max_rounds", 5)):
            state["phase"] = "DEADLOCKED"
            state["write_owner"] = None
            state["next_actor"] = "user"
        else:
            state["phase"] = "REVISING"
            state["write_owner"] = None
            state["next_actor"] = architect
    elif act == "REVISE":
        state["phase"] = "CHALLENGING"
        state["write_owner"] = None
        state["next_actor"] = reviewer
    elif act == "APPROVE":
        if state.get("auto_execute", True):
            state["phase"] = "EXECUTING"
            state["write_owner"] = executor
            state["next_actor"] = executor
        else:
            state["phase"] = "APPROVED"
            state["write_owner"] = None
            state["next_actor"] = "user"
    elif act == "HANDOFF":
        state["phase"] = "VERIFYING"
        state["write_owner"] = None
        state["next_actor"] = reviewer
    elif act == "APPROVE_IMPL":
        state["phase"] = "DONE"
        state["write_owner"] = None
        state["next_actor"] = None
    elif act == "REJECT_IMPL":
        state["phase"] = "EXECUTING"
        state["write_owner"] = executor
        state["next_actor"] = executor
    elif act == "RESUME_REQUEST":
        if state["phase"] == "IDLE":
            state["phase"] = "DRAFTING"
            state["next_actor"] = architect


def post_message(
    project_dir: str,
    sender: str,
    action: str,
    summary: str,
    target: Optional[str] = None,
    details: str = "",
    artifacts: Optional[list[str]] = None,
    auto_wake: bool = True,
) -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    act = action.upper().strip()
    if act == "QUOTA_EXHAUSTED":
        exhausted = sender if sender in VALID_AGENTS else _other_agent(target if target in VALID_AGENTS else "agy")
        return report_quota_exhausted(
            project_dir,
            exhausted_agent=exhausted,
            reason=f"{summary}\n{details}".strip(),
            detected_by="post_message",
            start_watchdog=auto_wake,
        )
    if act == "QUOTA_RECOVERED":
        return mark_quota_recovered(
            project_dir,
            recovered_by=sender,
            note=summary,
            wake_agents=auto_wake,
        )

    resolved_target = _resolve_target(sender, target)

    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        _apply_transition(state, sender, act)
        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = utc_now_iso()
        entry = {
            "seq": seq,
            "ts": state["updated_at"],
            "sender": sender,
            "target": resolved_target,
            "action": act,
            "summary": summary,
            "details": details,
            "artifacts": artifacts or [],
            "phase_after": state["phase"],
        }
        append_jsonl(pdir / "board.jsonl", entry)
        atomic_write_json(state_path, state)
        if state.get("phase") != "QUOTA_WAIT":
            _write_signal_file(pdir, resolved_target, seq, sender, summary, action=act)

    _update_registry(project_dir, state["project_key"], state)

    wake_results: dict[str, Any] = {}
    if auto_wake and not state.get("paused") and state.get("phase") != "QUOTA_WAIT":
        wake_targets = (
            [a for a in VALID_AGENTS if a != sender]
            if resolved_target == "all"
            else ([resolved_target] if resolved_target in VALID_AGENTS and resolved_target != sender else [])
        )
        wake_prompt = (
            f"[dual-agent-collab 通知] 项目 `{state['project_dir']}` (key={state['project_key']}) "
            f"收到来自 `{sender}` 的 `{act}` (seq={seq}, phase={state['phase']}): {summary}\n"
            f"请使用 dual-agent-collab 工具读取状态 (`collab_get_status`)、计划 (`plan.md`) 与消息板 (`collab_read_board`) 后继续处理。"
        )
        for wt in wake_targets:
            wake_results[wt] = wake_peer(
                project_dir,
                wt,
                prompt=wake_prompt,
                trigger_seq=seq,
            )

    return {
        "ok": True,
        "entry": entry,
        "state": _enrich_watcher_state(state),
        "wake_results": wake_results,
    }


def pause_project(project_dir: str, by: str = "agy", reason: str = "") -> dict[str, Any]:
    return post_message(
        project_dir,
        sender=by,
        action="PAUSE",
        summary=reason or f"Paused by {by}",
        target="all",
        auto_wake=False,
    )


def resume_project(
    project_dir: str,
    by: str = "agy",
    note: str = "",
    wake_peer_flag: bool = True,
) -> dict[str, Any]:
    return post_message(
        project_dir,
        sender=by,
        action="RESUME",
        summary=note or f"Resumed by {by}",
        target=_other_agent(by) if by in VALID_AGENTS else "all",
        auto_wake=wake_peer_flag,
    )


def register_watcher(project_dir: str, agent: str, pid: int, after_seq: int) -> None:
    if agent not in VALID_AGENTS:
        raise ValueError(f"Invalid agent: {agent}")
    pdir = _ensure_project_exists(project_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        state.setdefault("watchers", {})[agent] = {
            "pid": int(pid),
            "after_seq": int(after_seq),
            "started_at": utc_now_iso(),
            "started_epoch_ms": int(time.time() * 1000),
        }
        atomic_write_json(state_path, state)


def unregister_watcher(project_dir: str, agent: str, pid: int) -> None:
    pdir = _project_root(project_dir)
    if not (pdir / "state.json").exists():
        return
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        cur = (state.get("watchers") or {}).get(agent)
        if cur and int(cur.get("pid", -1)) == int(pid):
            state["watchers"][agent] = None
            atomic_write_json(state_path, state)


def wake_peer(
    project_dir: str,
    target: str,
    prompt: str = "",
    trigger_seq: Optional[int] = None,
    allow_spawn: bool = False,
) -> dict[str, Any]:
    if target not in VALID_AGENTS:
        raise ValueError(f"Invalid wake target: {target}")

    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)

    with FileLock(pdir / ".lock"):
        state = read_json(pdir / "state.json")
        if state.get("paused"):
            return {"ok": False, "skipped": "paused", "target": target, "project_key": state["project_key"]}
        if state.get("phase") == "QUOTA_WAIT":
            return {
                "ok": False,
                "skipped": "quota_wait",
                "target": target,
                "project_key": state["project_key"],
                "quota_wait": state.get("quota_wait"),
            }

        seq = trigger_seq if trigger_seq is not None else int(state.get("last_seq", 0))
        full_prompt = prompt or (
            f"请继续项目 `{abs_dir}` (project_key={state['project_key']}) 的 dual-agent-collab 协作任务："
            f"当前阶段 {state['phase']}，write_owner={state.get('write_owner')}，next_actor={state.get('next_actor')}。"
            f"请先调用 `collab_get_status` / `collab_read_board` 查看最新进展后执行你的职责。"
        )
        # Always update signal file so a racing hot watcher sees the wake request
        _write_signal_file(pdir, target, seq, sender=_other_agent(target), prompt=full_prompt, action="WAKE")

        watcher = (state.get("watchers") or {}).get(target)
        if watcher and is_pid_alive(watcher.get("pid")):
            return {
                "ok": True,
                "mode": "hot_watcher",
                "target": target,
                "pid": watcher["pid"],
                "seq": seq,
                "project_key": state["project_key"],
            }

    # Cold wake (outside project lock)
    if target == "agy":
        return _cold_wake_agy(abs_dir, pdir, state, full_prompt)
    return _cold_wake_codex(abs_dir, pdir, state, full_prompt, allow_spawn=allow_spawn)


def _cold_wake_agy(abs_dir: str, pdir: Path, state: dict[str, Any], prompt: str) -> dict[str, Any]:
    rt = read_json(_runtime_file(), default={}) or {}
    ls_addr = (rt.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    csrf = (rt.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    norm = normalize_project_path(abs_dir)
    ws_entry = (rt.get("by_workspace") or {}).get(norm, {})
    proj_id = (
        (state.get("bindings") or {}).get("agy_project_id")
        or ws_entry.get("project_id")
        or rt.get("project_id")
        or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
    )
    if not ls_addr or not csrf or not proj_id:
        return {
            "ok": False,
            "mode": "agy_unavailable",
            "target": "agy",
            "reason": "Missing Antigravity runtime info (ls_address, csrf_token, or project_id). Open Antigravity in a session once to populate runtime.",
        }

    base = ls_addr if ls_addr.startswith(("http://", "https://")) else f"http://{ls_addr}"
    url = f"{base.rstrip('/')}/product.v1.ConversationService/CreateConversation"
    body = json.dumps({"projectId": proj_id, "prompt": prompt}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
    except urllib.error.URLError as exc:
        return {"ok": False, "mode": "agy_http_error", "target": "agy", "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "mode": "agy_http_error", "target": "agy", "error": str(exc)}

    conv_id = (
        parsed.get("conversationId")
        or parsed.get("id")
        or (parsed.get("conversation") or {}).get("id")
        or (parsed.get("conversation") or {}).get("conversationId")
    )
    if conv_id:
        with FileLock(pdir / ".lock"):
            st = read_json(pdir / "state.json")
            st.setdefault("bindings", {})["agy_conversation_id"] = conv_id
            st["updated_at"] = utc_now_iso()
            atomic_write_json(pdir / "state.json", st)

    return {
        "ok": True,
        "mode": "agy_http_api",
        "target": "agy",
        "conversation_id": conv_id,
        "response": parsed,
    }


def _cold_wake_codex(
    abs_dir: str,
    pdir: Path,
    state: dict[str, Any],
    prompt: str,
    allow_spawn: bool = False,
) -> dict[str, Any]:
    codex_exe = find_codex_exe()
    if not codex_exe:
        return {"ok": False, "mode": "codex_missing", "target": "codex", "error": "codex.exe not found"}

    thread_id = (state.get("bindings") or {}).get("codex_thread_id")
    if thread_id:
        try:
            proc = subprocess.run(
                [codex_exe, "queue", "--thread", thread_id, "--message", prompt, "--resume", "-C", abs_dir],
                cwd=abs_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode == 0:
                return {
                    "ok": True,
                    "mode": "codex_queue",
                    "target": "codex",
                    "thread_id": thread_id,
                    "stdout": proc.stdout.strip(),
                }
            combined_out = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
            if is_quota_error_text(combined_out):
                q_res = report_quota_exhausted(
                    abs_dir,
                    exhausted_agent="codex",
                    reason=combined_out[:400],
                    detected_by="codex_queue_error",
                    start_watchdog=True,
                )
                return {
                    "ok": False,
                    "mode": "codex_quota_exhausted",
                    "target": "codex",
                    "thread_id": thread_id,
                    "quota_wait": q_res.get("quota_wait"),
                }
        except Exception:
            pass

        cmd = [codex_exe, "exec", "resume", thread_id, prompt]
        mode = "codex_exec_resume"
    elif allow_spawn:
        cmd = [codex_exe, "exec", "-C", abs_dir, prompt]
        mode = "codex_exec_spawn"
    else:
        return {
            "ok": False,
            "mode": "codex_unbound",
            "target": "codex",
            "hint": "Codex has not joined this project yet; open Codex in this project directory and run collab_join_project (or wait until Codex joins).",
        }

    log_path = pdir / "logs" / f"codex_wake_{int(time.time())}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    log_fh = open(log_path, "a", encoding="utf-8")
    try:
        bg = subprocess.Popen(
            cmd,
            cwd=abs_dir,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
    finally:
        log_fh.close()
    return {"ok": True, "mode": mode, "target": "codex", "pid": bg.pid, "log_path": str(log_path)}


def _build_assistant_prompt(
    abs_dir: str,
    requested_by: str,
    task: str,
    scope_files: Optional[list[str]],
) -> str:
    scope_text = ", ".join(scope_files) if scope_files else "(按任务需求自主定位)"
    return (
        f"You are the DSH assistant worker inside project `{abs_dir}`.\n"
        f"Requested by: {requested_by}\n"
        f"Allowed/Focus scope files: {scope_text}\n\n"
        f"Task:\n{task}\n\n"
        "Requirements:\n"
        "- Work strictly inside the project directory above.\n"
        "- Keep output concise, structured, and verifiable (list edited/checked files and command results).\n"
    )


def delegate_assistant(
    project_dir: str,
    requested_by: str,
    task: str,
    runner: str = "dsh",
    scope_files: Optional[list[str]] = None,
    shell_cmd: Optional[str] = None,
    async_mode: bool = True,
    wake_on_done: bool = True,
    timeout_sec: int = 600,
) -> dict[str, Any]:
    if requested_by not in VALID_AGENTS:
        raise ValueError(f"Invalid requested_by: {requested_by}")
    if runner not in ("dsh", "shell"):
        raise ValueError(f"Invalid runner: {runner}. Expected 'dsh' or 'shell'.")
    if runner == "shell" and not shell_cmd:
        raise ValueError("shell_cmd is required when runner='shell'.")

    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)
    job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:4]}"
    job_dir = pdir / "assistant" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    prompt_text = shell_cmd if runner == "shell" else _build_assistant_prompt(abs_dir, requested_by, task, scope_files)
    atomic_write_text(job_dir / "prompt.txt", prompt_text or "")

    now = utc_now_iso()
    job_meta = {
        "job_id": job_id,
        "project_dir": abs_dir,
        "project_key": compute_project_key(abs_dir),
        "requested_by": requested_by,
        "runner": runner,
        "task": task,
        "scope_files": scope_files or [],
        "shell_cmd": shell_cmd,
        "wake_on_done": bool(wake_on_done),
        "timeout_sec": int(timeout_sec),
        "status": "running",
        "pid": None,
        "returncode": None,
        "created_at": now,
        "finished_at": None,
        "output_path": str(job_dir / "output.md"),
        "stderr_path": str(job_dir / "stderr.log"),
    }

    with FileLock(pdir / ".lock"):
        atomic_write_json(job_dir / "job.json", job_meta)
        state_path = pdir / "state.json"
        state = read_json(state_path)
        state.setdefault("assistant_jobs", {})[job_id] = {
            "job_id": job_id,
            "runner": runner,
            "requested_by": requested_by,
            "task": task[:120],
            "status": "running",
            "created_at": now,
            "finished_at": None,
        }
        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = now
        append_jsonl(
            pdir / "board.jsonl",
            {
                "seq": seq,
                "ts": now,
                "sender": requested_by,
                "target": "assistant",
                "action": "ASSISTANT_START",
                "summary": f"Delegated {runner} job {job_id}: {task[:120]}",
                "details": json.dumps({"job_id": job_id, "runner": runner}, ensure_ascii=False),
                "artifacts": [str(job_dir / "job.json")],
                "phase_after": state["phase"],
            },
        )
        atomic_write_json(state_path, state)

    if not async_mode:
        return run_assistant_job(abs_dir, job_id)

    runner_script = Path(__file__).resolve().parent / "assistant_runner.py"
    env = os.environ.copy()
    env["DUAL_COLLAB_HOME"] = str(get_collab_home())
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    log_fh = open(job_dir / "runner.log", "a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            [get_python_exe(), str(runner_script), "--project", abs_dir, "--job", job_id],
            cwd=abs_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
    finally:
        log_fh.close()

    with FileLock(pdir / ".lock"):
        jm = read_json(job_dir / "job.json")
        jm["pid"] = proc.pid
        atomic_write_json(job_dir / "job.json", jm)

    return {
        "ok": True,
        "job_id": job_id,
        "status": "running",
        "pid": proc.pid,
        "output_path": str(job_dir / "output.md"),
    }


def run_assistant_job(project_dir: str, job_id: str) -> dict[str, Any]:
    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)
    job_dir = pdir / "assistant" / job_id
    job_meta = read_json(job_dir / "job.json")
    if not job_meta:
        raise FileNotFoundError(f"Assistant job not found: {job_id}")

    prompt_text = (job_dir / "prompt.txt").read_text(encoding="utf-8") if (job_dir / "prompt.txt").exists() else ""
    runner = job_meta["runner"]
    timeout_sec = int(job_meta.get("timeout_sec", 600))

    rc = 1
    stdout_text = ""
    stderr_text = ""
    try:
        if runner == "dsh":
            dsh_cmd = find_dsh_command()
            if not dsh_cmd:
                raise FileNotFoundError("DSH CLI entrypoint not found.")
            proc = subprocess.run(
                dsh_cmd,
                input=prompt_text,
                cwd=abs_dir,
                env=build_dsh_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            rc = proc.returncode
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
        else:
            proc = subprocess.run(
                job_meta["shell_cmd"],
                shell=True,
                cwd=abs_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            rc = proc.returncode
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        rc = 124
        stdout_text = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr_text = f"Timeout after {timeout_sec}s\n" + (exc.stderr if isinstance(exc.stderr, str) else "")
    except Exception as exc:
        rc = 1
        stderr_text = f"Runner exception: {exc}\n"

    atomic_write_text(job_dir / "output.md", stdout_text)
    atomic_write_text(job_dir / "stderr.log", stderr_text)

    status = "done" if rc == 0 else "failed"
    action = "ASSISTANT_DONE" if rc == 0 else "ASSISTANT_FAIL"
    now = utc_now_iso()
    requester = job_meta["requested_by"]

    with FileLock(pdir / ".lock"):
        job_meta = read_json(job_dir / "job.json")
        job_meta["status"] = status
        job_meta["returncode"] = rc
        job_meta["finished_at"] = now
        atomic_write_json(job_dir / "job.json", job_meta)

        state_path = pdir / "state.json"
        state = read_json(state_path)
        st_job = state.setdefault("assistant_jobs", {}).setdefault(job_id, {})
        st_job.update({"status": status, "returncode": rc, "finished_at": now})

        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = now
        summary = f"Assistant job {job_id} ({runner}) {status} (rc={rc})"
        append_jsonl(
            pdir / "board.jsonl",
            {
                "seq": seq,
                "ts": now,
                "sender": "assistant",
                "target": requester,
                "action": action,
                "summary": summary,
                "details": stdout_text[:1000],
                "artifacts": [str(job_dir / "output.md")],
                "phase_after": state["phase"],
            },
        )
        atomic_write_json(state_path, state)
        _write_signal_file(pdir, requester, seq, sender="assistant", prompt=summary, action=action)

    _update_registry(abs_dir, state["project_key"], state)

    wake_res = None
    if job_meta.get("wake_on_done", True) and not state.get("paused"):
        wake_res = wake_peer(
            abs_dir,
            requester,
            prompt=f"[DSH 助理完成任务 {job_id}] 状态={status} (rc={rc})。输出文件: {job_dir / 'output.md'}",
            trigger_seq=seq,
        )

    return {
        "ok": rc == 0,
        "job": job_meta,
        "output_preview": stdout_text[:2000],
        "wake_result": wake_res,
    }


def get_assistant_status(project_dir: str, job_id: Optional[str] = None) -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    if job_id:
        job_dir = pdir / "assistant" / job_id
        jm = read_json(job_dir / "job.json")
        if not jm:
            raise FileNotFoundError(f"Job not found: {job_id}")
        out = (job_dir / "output.md").read_text(encoding="utf-8") if (job_dir / "output.md").exists() else ""
        err = (job_dir / "stderr.log").read_text(encoding="utf-8") if (job_dir / "stderr.log").exists() else ""
        return {"ok": True, "job": jm, "output": out, "stderr": err}

    state = read_json(pdir / "state.json")
    jobs = state.get("assistant_jobs") or {}
    return {"ok": True, "project_key": state["project_key"], "jobs": jobs}


def register_quota_watchdog(project_dir: str, pid: int) -> None:
    pdir = _ensure_project_exists(project_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        qw = state.get("quota_wait")
        if isinstance(qw, dict):
            qw["watchdog_pid"] = int(pid)
            state["updated_at"] = utc_now_iso()
            atomic_write_json(state_path, state)


def update_quota_probe(
    project_dir: str,
    probe_attempts: int,
    retry_after_sec: int,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    pdir = _ensure_project_exists(project_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        qw = state.get("quota_wait")
        if not isinstance(qw, dict):
            return {"ok": False, "error": "not_in_quota_wait"}
        delay = max(1, int(retry_after_sec))
        next_epoch = time.time() + delay
        qw["probe_attempts"] = int(probe_attempts)
        qw["retry_after_sec"] = delay
        qw["next_probe_epoch"] = next_epoch
        qw["next_probe_at"] = datetime.fromtimestamp(next_epoch, tz=timezone.utc).isoformat(timespec="seconds")
        if reason:
            qw["last_probe_error"] = reason[:400]
        state["updated_at"] = utc_now_iso()
        atomic_write_json(state_path, state)
        return {"ok": True, "quota_wait": qw}


def ensure_quota_watchdog(project_dir: str) -> dict[str, Any]:
    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)
    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        if state.get("phase") != "QUOTA_WAIT" or state.get("paused") or not state.get("quota_wait"):
            return {"ok": False, "skipped": "not_in_quota_wait"}
        qw = state["quota_wait"]
        existing_pid = qw.get("watchdog_pid")
        if existing_pid and is_pid_alive(existing_pid):
            return {"ok": True, "already_running": True, "pid": existing_pid}

    watchdog_script = Path(__file__).resolve().parent / "quota_watchdog.py"
    env = os.environ.copy()
    env["DUAL_COLLAB_HOME"] = str(get_collab_home())
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    log_path = pdir / "logs" / "quota_watchdog.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            [get_python_exe(), str(watchdog_script), "--project", abs_dir],
            cwd=abs_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
    finally:
        log_fh.close()

    register_quota_watchdog(abs_dir, proc.pid)
    return {"ok": True, "already_running": False, "pid": proc.pid, "log_path": str(log_path)}


def report_quota_exhausted(
    project_dir: str,
    exhausted_agent: str,
    reason: str = "",
    retry_after_sec: Optional[int] = None,
    reset_at: Optional[str] = None,
    detected_by: str = "agent_report",
    start_watchdog: bool = True,
) -> dict[str, Any]:
    if exhausted_agent not in VALID_AGENTS:
        raise ValueError(f"Invalid exhausted_agent: {exhausted_agent}")
    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)
    silent_agent = _other_agent(exhausted_agent)

    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        existing_qw = state.get("quota_wait") if state.get("phase") == "QUOTA_WAIT" else None
        if isinstance(existing_qw, dict):
            prev_phase = existing_qw.get("prev_phase") or "DRAFTING"
            prev_write_owner = existing_qw.get("prev_write_owner")
            prev_next_actor = existing_qw.get("prev_next_actor")
            probe_attempts = int(existing_qw.get("probe_attempts", 0)) + 1
            watchdog_pid = existing_qw.get("watchdog_pid")
        else:
            prev_phase = state.get("prev_phase") if state.get("phase") == "PAUSED" else state.get("phase", "DRAFTING")
            prev_write_owner = state.get("write_owner")
            prev_next_actor = state.get("next_actor")
            probe_attempts = 0
            watchdog_pid = None

        parsed_sec, parsed_reset = parse_retry_after_sec(reason, default_sec=0)
        if retry_after_sec is not None:
            delay_sec = max(1, int(retry_after_sec))
        elif parsed_sec > 0:
            delay_sec = parsed_sec
        else:
            delay_sec = QUOTA_BACKOFF_SCHEDULE[min(probe_attempts, len(QUOTA_BACKOFF_SCHEDULE) - 1)]

        now_epoch = time.time()
        next_epoch = now_epoch + delay_sec
        now_iso = utc_now_iso()
        qw = {
            "exhausted_agent": exhausted_agent,
            "silent_agent": silent_agent,
            "prev_phase": prev_phase,
            "prev_write_owner": prev_write_owner,
            "prev_next_actor": prev_next_actor,
            "reason": (reason or "quota_exhausted")[:500],
            "detected_by": detected_by,
            "detected_at": now_iso,
            "retry_after_sec": delay_sec,
            "next_probe_epoch": next_epoch,
            "next_probe_at": datetime.fromtimestamp(next_epoch, tz=timezone.utc).isoformat(timespec="seconds"),
            "reset_at": reset_at or parsed_reset,
            "probe_attempts": probe_attempts,
            "watchdog_pid": watchdog_pid,
        }

        state["phase"] = "QUOTA_WAIT"
        state["write_owner"] = None
        state["next_actor"] = None
        state["quota_wait"] = qw
        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        state["updated_at"] = now_iso

        # Silent wait policy: log event to board.jsonl, do NOT write active wake signal or wake silent_agent
        append_jsonl(
            pdir / "board.jsonl",
            {
                "seq": seq,
                "ts": now_iso,
                "sender": exhausted_agent,
                "target": silent_agent,
                "action": "QUOTA_EXHAUSTED",
                "summary": f"{exhausted_agent} quota exhausted; entering silent QUOTA_WAIT (retry in {delay_sec}s)",
                "details": json.dumps(qw, ensure_ascii=False),
                "artifacts": [],
                "phase_after": "QUOTA_WAIT",
            },
        )
        atomic_write_json(state_path, state)

    _update_registry(abs_dir, state["project_key"], state)
    wd_res = ensure_quota_watchdog(abs_dir) if (start_watchdog and not state.get("paused")) else None
    return {
        "ok": True,
        "state": get_status(abs_dir),
        "quota_wait": qw,
        "watchdog": wd_res,
    }


def mark_quota_recovered(
    project_dir: str,
    recovered_by: str = "watchdog",
    note: str = "",
    wake_agents: bool = True,
) -> dict[str, Any]:
    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)

    with FileLock(pdir / ".lock"):
        state_path = pdir / "state.json"
        state = read_json(state_path)
        qw = state.get("quota_wait")
        if state.get("phase") != "QUOTA_WAIT" or not isinstance(qw, dict):
            return {"ok": True, "already_active": True, "state": _enrich_watcher_state(state)}

        exhausted = qw.get("exhausted_agent", "codex")
        silent = qw.get("silent_agent", _other_agent(exhausted))
        restored_phase = qw.get("prev_phase") or "DRAFTING"
        restored_write_owner = qw.get("prev_write_owner")
        restored_next_actor = qw.get("prev_next_actor")

        state["phase"] = restored_phase
        state["write_owner"] = restored_write_owner
        state["next_actor"] = restored_next_actor
        state["quota_wait"] = None

        seq = int(state.get("last_seq", 0)) + 1
        state["last_seq"] = seq
        now_iso = utc_now_iso()
        state["last_quota_recovered_at"] = now_iso
        state["updated_at"] = now_iso
        summary = note or f"{exhausted} quota recovered; resumed {restored_phase}"
        append_jsonl(
            pdir / "board.jsonl",
            {
                "seq": seq,
                "ts": now_iso,
                "sender": recovered_by,
                "target": "all",
                "action": "QUOTA_RECOVERED",
                "summary": summary,
                "details": json.dumps({"exhausted_agent": exhausted, "silent_agent": silent, "restored_phase": restored_phase}, ensure_ascii=False),
                "artifacts": [],
                "phase_after": restored_phase,
            },
        )
        atomic_write_json(state_path, state)
        _write_signal_file(pdir, "all", seq, sender=recovered_by, prompt=summary, action="QUOTA_RECOVERED")

    _update_registry(abs_dir, state["project_key"], state)

    wake_results: dict[str, Any] = {}
    if wake_agents and not state.get("paused"):
        msg = (
            f"[dual-agent-collab 额度恢复通知] `{exhausted}` 额度已恢复，项目 `{abs_dir}` 已恢复至阶段 `{restored_phase}` "
            f"(write_owner={restored_write_owner}, next_actor={restored_next_actor})。请读取最新状态与消息板继续协作。"
        )
        wake_results[silent] = wake_peer(abs_dir, silent, prompt=msg, trigger_seq=seq)
        wake_results[exhausted] = wake_peer(abs_dir, exhausted, prompt=msg, trigger_seq=seq)

    return {
        "ok": True,
        "state": get_status(abs_dir),
        "wake_results": wake_results,
    }


def check_codex_quota_error(
    project_dir: str,
    codex_logs_db: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Lightweight check of recent Codex wake logs & SQLite logs for quota exhaustion on this project's thread."""
    if os.environ.get("DUAL_COLLAB_DISABLE_CODEX_LOG_WATCH") == "1":
        return None
    abs_dir = os.path.abspath(os.path.expanduser(project_dir))
    pdir = _ensure_project_exists(abs_dir)
    state = read_json(pdir / "state.json")
    if not state or state.get("phase") in ("QUOTA_WAIT", "PAUSED", "DONE", "DEADLOCKED"):
        return None

    thread_id = (state.get("bindings") or {}).get("codex_thread_id")
    updated_iso = state.get("updated_at") or ""
    recovered_iso = state.get("last_quota_recovered_at") or ""
    try:
        since_epoch = datetime.fromisoformat(updated_iso).timestamp() - 2
    except Exception:
        since_epoch = time.time() - 3600
    if recovered_iso:
        try:
            since_epoch = max(since_epoch, datetime.fromisoformat(recovered_iso).timestamp() + 1)
        except Exception:
            pass

    # 1. Inspect recent codex_wake logs for this project
    logs_dir = pdir / "logs"
    if logs_dir.is_dir():
        wake_logs = sorted(logs_dir.glob("codex_wake_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for lp in wake_logs[:3]:
            if lp.stat().st_mtime < since_epoch:
                break
            try:
                tail = lp.read_text(encoding="utf-8", errors="replace")[-4000:]
            except OSError:
                continue
            if is_quota_error_text(tail):
                return report_quota_exhausted(
                    abs_dir,
                    exhausted_agent="codex",
                    reason=tail[-400:],
                    detected_by="codex_wake_log",
                    start_watchdog=True,
                )

    # 2. Inspect ~/.codex/logs_2.sqlite read-only for matching thread_id (including INFO Turn error logs)
    if thread_id:
        db_path = Path(codex_logs_db) if codex_logs_db else (Path.home() / ".codex" / "logs_2.sqlite")
        if db_path.is_file():
            try:
                uri = f"file:{db_path.as_posix()}?mode=ro"
                con = sqlite3.connect(uri, uri=True, timeout=0.5)
                try:
                    rows = con.execute(
                        "SELECT feedback_log_body FROM logs "
                        "WHERE thread_id = ? AND ts >= ? AND ("
                        "  level IN ('ERROR','WARN') "
                        "  OR feedback_log_body LIKE '%Turn error:%' "
                        "  OR feedback_log_body LIKE '%hit your usage limit%' "
                        "  OR feedback_log_body LIKE '%usage_limit%' "
                        "  OR feedback_log_body LIKE '%rate_limit%'"
                        ") ORDER BY id DESC LIMIT 20",
                        (thread_id, int(since_epoch)),
                    ).fetchall()
                finally:
                    con.close()
                for (body,) in rows:
                    if body and is_quota_error_text(body):
                        return report_quota_exhausted(
                            abs_dir,
                            exhausted_agent="codex",
                            reason=str(body)[-400:],
                            detected_by="codex_sqlite_log",
                            start_watchdog=True,
                        )
            except Exception:
                pass
    return None
