#!/usr/bin/env python3
"""Portable installer for dual-agent-collab (Python 3 standard library only).

What it does
------------
1. Copies ``src/*.py`` into ``<COLLAB_HOME>`` (default ``~/.dual_collab``).
2. Installs both agent skills:
   - ``~/.gemini/config/skills/dual-agent-collab/SKILL.md``
   - ``~/.codex/skills/dual-agent-collab/SKILL.md``
3. Safely merges ``~/.gemini/config/hooks.json`` and
   ``~/.gemini/config/mcp_config.json`` (all unrelated hooks/servers preserved).
4. Prints the exact ``codex mcp add dual_collab ...`` command and optionally
   runs it when ``--register-codex`` is passed.

Typical usage::

    python install.py
    python install.py --python "C:\\Python312\\python.exe" --home "C:\\dual_collab"
    python install.py --dry-run
    python install.py --register-codex
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
TEMPLATES_DIR = REPO_ROOT / "templates"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _log(kind: str, message: str) -> None:
    print(f"[{kind}] {message}", flush=True)


def _env_path(env_name: str, default: Path) -> Path:
    raw = os.environ.get(env_name, "").strip()
    return Path(raw).expanduser() if raw else default


def _substitute(value: Any, python_exe: str, collab_home: Path) -> Any:
    """Recursively replace installer placeholders inside a JSON structure."""
    if isinstance(value, dict):
        return {key: _substitute(item, python_exe, collab_home) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, python_exe, collab_home) for item in value]
    if isinstance(value, str):
        return value.replace("<PYTHON_EXE>", python_exe).replace("<COLLAB_HOME>", collab_home.as_posix())
    return value


def _load_template(name: str, python_exe: str, collab_home: Path) -> dict[str, Any]:
    path = TEMPLATES_DIR / name
    if not path.is_file():
        raise SystemExit(f"[error] Missing template file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[error] Invalid JSON in template {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"[error] Template {path} must contain a JSON object.")
    return _substitute(data, python_exe, collab_home)


def _read_json_object(path: Path, dry_run: bool) -> dict[str, Any]:
    """Read a JSON object; on malformed/unreadable input keep a backup and start fresh."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        _log("warn", f"Cannot parse {path} ({exc}); a .bak copy will be kept.")
        if not dry_run:
            backup = path.with_name(path.name + ".bak")
            try:
                shutil.copy2(path, backup)
            except OSError:
                pass
        return {}
    if not isinstance(data, dict):
        _log("warn", f"{path} does not contain a JSON object; a .bak copy will be kept.")
        if not dry_run:
            backup = path.with_name(path.name + ".bak")
            try:
                shutil.copy2(path, backup)
            except OSError:
                pass
        return {}
    return data


def _write_json(path: Path, data: dict[str, Any], dry_run: bool) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if dry_run:
        _log("dry-run", f"would write {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    os.replace(tmp, path)
    _log("ok", f"wrote {path}")


def _copy_file(src: Path, dest: Path, dry_run: bool) -> None:
    if not src.is_file():
        raise SystemExit(f"[error] Missing source file: {src}")
    if dry_run:
        _log("dry-run", f"would copy {src} -> {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    _log("ok", f"copied {src.name} -> {dest}")


# ---------------------------------------------------------------------------
# Install steps
# ---------------------------------------------------------------------------
def install_sources(collab_home: Path, dry_run: bool) -> int:
    if not SRC_DIR.is_dir():
        raise SystemExit(f"[error] Missing source directory: {SRC_DIR}")
    py_files = sorted(path for path in SRC_DIR.glob("*.py") if path.is_file())
    if not py_files:
        raise SystemExit(f"[error] No Python sources found in {SRC_DIR}")
    if not dry_run:
        collab_home.mkdir(parents=True, exist_ok=True)
    for src in py_files:
        _copy_file(src, collab_home / src.name, dry_run)
    return len(py_files)


def install_skills(gemini_dir: Path, codex_dir: Path, dry_run: bool) -> None:
    agy_skill_src = REPO_ROOT / "skills" / "antigravity" / "dual-agent-collab" / "SKILL.md"
    codex_skill_src = REPO_ROOT / "skills" / "codex" / "dual-agent-collab" / "SKILL.md"
    _copy_file(agy_skill_src, gemini_dir / "skills" / "dual-agent-collab" / "SKILL.md", dry_run)
    _copy_file(codex_skill_src, codex_dir / "skills" / "dual-agent-collab" / "SKILL.md", dry_run)


def merge_hooks(config_path: Path, rendered: dict[str, Any], dry_run: bool) -> None:
    existing = _read_json_object(config_path, dry_run)
    merged = dict(existing)
    for group_name, group_events in rendered.items():
        if not isinstance(group_events, dict):
            continue
        current = merged.get(group_name)
        if not isinstance(current, dict):
            merged[group_name] = group_events
            continue
        # Preserve other lifecycle events in our own group; refresh SessionStart / Stop.
        updated = dict(current)
        updated.update(group_events)
        merged[group_name] = updated
    _write_json(config_path, merged, dry_run)


def merge_mcp_config(config_path: Path, rendered: dict[str, Any], dry_run: bool) -> None:
    existing = _read_json_object(config_path, dry_run)
    merged = dict(existing)
    current_servers = merged.get("mcpServers")
    servers = dict(current_servers) if isinstance(current_servers, dict) else {}
    new_servers = rendered.get("mcpServers")
    if isinstance(new_servers, dict):
        servers.update(new_servers)
    merged["mcpServers"] = servers
    _write_json(config_path, merged, dry_run)


def register_codex(python_exe: str, collab_home: Path, dry_run: bool) -> bool:
    mcp_server = collab_home / "mcp_server.py"
    cmd = ["codex", "mcp", "add", "dual_collab", "--", python_exe, str(mcp_server)]

    _log("next", "Register the MCP server with Codex:")
    print(f'  codex mcp add dual_collab -- "{python_exe}" "{mcp_server}"', flush=True)

    if not dry_run and not shutil.which("codex"):
        _log("warn", "codex CLI was not found on PATH; run the command above manually.")
        return False
    if dry_run:
        _log("dry-run", "would run the command above (skipped)")
        return True

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        _log("warn", f"Could not run codex mcp add: {exc}")
        return False

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        _log("warn", f"codex mcp add exited with code {proc.returncode}: {detail}")
        return False
    _log("ok", "Registered Codex MCP server 'dual_collab'.")
    return True


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install dual-agent-collab for Antigravity, Codex, and the DSH assistant worker.",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter used by hooks and the MCP server (default: sys.executable).",
    )
    parser.add_argument(
        "--home",
        default=str(Path.home() / ".dual_collab"),
        help="Collaboration hub directory (default: ~/.dual_collab).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show every action without writing or running anything.",
    )
    parser.add_argument(
        "--register-codex",
        action="store_true",
        help="Run 'codex mcp add dual_collab ...' after installing (requires the codex CLI).",
    )
    parser.add_argument(
        "--gemini-dir",
        default=str(_env_path("DUAL_COLLAB_GEMINI_DIR", Path.home() / ".gemini" / "config")),
        help="Antigravity config directory (default: ~/.gemini/config).",
    )
    parser.add_argument(
        "--codex-dir",
        default=str(_env_path("DUAL_COLLAB_CODEX_DIR", Path.home() / ".codex")),
        help="Codex home directory (default: ~/.codex).",
    )
    args = parser.parse_args(argv)

    python_exe = str(Path(args.python).expanduser())
    collab_home = Path(args.home).expanduser().resolve()
    gemini_dir = Path(args.gemini_dir).expanduser().resolve()
    codex_dir = Path(args.codex_dir).expanduser().resolve()
    dry_run = bool(args.dry_run)

    print("=" * 72)
    print(" dual-agent-collab installer")
    print("=" * 72)
    print(f" repo         : {REPO_ROOT}")
    print(f" collab home  : {collab_home}")
    print(f" python       : {python_exe}")
    print(f" gemini dir   : {gemini_dir}")
    print(f" codex dir    : {codex_dir}")
    print(f" mode         : {'DRY RUN (nothing is written)' if dry_run else 'INSTALL'}")
    print("=" * 72)

    if not Path(python_exe).exists() and (os.sep in python_exe or python_exe.endswith(".exe")):
        _log("warn", f"Python interpreter does not exist yet: {python_exe}")

    copied = install_sources(collab_home, dry_run)
    _log("info", f"{copied} Python module(s) {'would be ' if dry_run else ''}installed into {collab_home}")

    install_skills(gemini_dir, codex_dir, dry_run)

    hooks_rendered = _load_template("agy_hooks.json", python_exe, collab_home)
    mcp_rendered = _load_template("agy_mcp_config.json", python_exe, collab_home)
    merge_hooks(gemini_dir / "hooks.json", hooks_rendered, dry_run)
    merge_mcp_config(gemini_dir / "mcp_config.json", mcp_rendered, dry_run)

    register_codex(python_exe, collab_home, dry_run)

    print()
    if dry_run:
        _log("done", "Dry run complete - no files were changed.")
    else:
        _log("done", "Installation complete. Restart Antigravity so the MCP server and hooks reload.")
        _log("hint", f"Hub data lives in {collab_home} (projects/, runtime/, registry.json).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
