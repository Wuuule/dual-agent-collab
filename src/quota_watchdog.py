"""Zero-token background quota recovery watchdog for dual-agent-collab."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_core  # noqa: E402

BACKOFF_SCHEDULE = (180, 300, 600, 900, 1800)


def _probe_recovery(project_dir: str, exhausted: str, attempt: int) -> tuple[bool, int | None, str]:
    probe_cmd = os.environ.get("DUAL_COLLAB_PROBE_CMD", "").strip()
    if probe_cmd:
        env = os.environ.copy()
        env["DUAL_COLLAB_EXHAUSTED_AGENT"] = exhausted
        env["DUAL_COLLAB_PROBE_ATTEMPT"] = str(attempt)
        try:
            proc = subprocess.run(
                probe_cmd,
                shell=True,
                cwd=project_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
            if proc.returncode == 0 and not collab_core.is_quota_error_text(combined):
                return True, None, combined or "probe ok"
            delay, _ = collab_core.parse_retry_after_sec(combined, default_sec=0)
            return False, (delay if delay > 0 else None), combined or f"probe exited {proc.returncode}"
        except Exception as exc:
            return False, None, f"probe error: {exc}"

    if exhausted == "codex":
        codex_exe = collab_core.find_codex_exe()
        if not codex_exe:
            return False, None, "codex.exe not found"
        try:
            proc = subprocess.run(
                [codex_exe, "exec", "--sandbox", "read-only", "-C", project_dir, "Reply with exactly: OK"],
                cwd=project_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
            if proc.returncode == 0 and not collab_core.is_quota_error_text(combined):
                return True, None, "codex probe ok"
            delay, _ = collab_core.parse_retry_after_sec(combined, default_sec=0)
            return False, (delay if delay > 0 else None), combined[-400:] or f"codex rc={proc.returncode}"
        except Exception as exc:
            return False, None, f"codex probe error: {exc}"

    # For Antigravity ("agy"): verify LS runtime is reachable/populated once cooldown expires
    rt = collab_core.read_json(collab_core._runtime_file(), default={}) or {}
    if rt.get("ls_address") and rt.get("csrf_token"):
        return True, None, "agy cooldown elapsed with live LS runtime"
    return False, None, "agy runtime unavailable"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Watch quota recovery for a dual-agent-collab project.")
    parser.add_argument("--project", required=True, help="Project directory")
    parser.add_argument("--poll-sec", type=float, default=5.0, help="Sleep step while waiting")
    args = parser.parse_args()

    abs_dir = os.path.abspath(os.path.expanduser(args.project))
    my_pid = os.getpid()
    collab_core.register_quota_watchdog(abs_dir, my_pid)
    poll_s = max(0.05, float(args.poll_sec))

    while True:
        st = collab_core.get_status(abs_dir)
        qw = st.get("quota_wait")
        if st.get("phase") != "QUOTA_WAIT" or st.get("paused") or not qw:
            print(json.dumps({"ok": True, "exited": "no_longer_quota_wait", "phase": st.get("phase")}, ensure_ascii=False))
            return 0

        next_probe_epoch = float(qw.get("next_probe_epoch", 0))
        now = time.time()
        if now < next_probe_epoch:
            time.sleep(min(poll_s, max(0.05, next_probe_epoch - now)))
            continue

        attempt = int(qw.get("probe_attempts", 0))
        exhausted = str(qw.get("exhausted_agent", ""))
        recovered, explicit_delay, msg = _probe_recovery(abs_dir, exhausted, attempt)

        if recovered:
            res = collab_core.mark_quota_recovered(
                abs_dir,
                recovered_by="watchdog",
                note=f"{exhausted} quota recovered after {attempt + 1} probe(s): {msg[:160]}",
                wake_agents=True,
            )
            print(json.dumps({"ok": True, "recovered": True, "result": res}, ensure_ascii=False))
            return 0

        next_attempt = attempt + 1
        delay_sec = explicit_delay if explicit_delay is not None else BACKOFF_SCHEDULE[min(next_attempt, len(BACKOFF_SCHEDULE) - 1)]
        collab_core.update_quota_probe(abs_dir, probe_attempts=next_attempt, retry_after_sec=delay_sec, reason=msg[:300])
        time.sleep(min(poll_s, max(0.05, float(delay_sec))))


if __name__ == "__main__":
    raise SystemExit(main())
