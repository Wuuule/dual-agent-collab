"""Zero-token blocking inbox watcher for reactive agent wake-up."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_core  # noqa: E402


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Wait for incoming messages for agy or codex.")
    parser.add_argument("--project", required=True, help="Project directory")
    parser.add_argument("--agent", required=True, choices=["agy", "codex"], help="Agent identity waiting for wake-up")
    parser.add_argument("--after-seq", type=int, default=None, help="Only match messages with seq > after-seq")
    parser.add_argument("--timeout", type=int, default=3600, help="Seconds before exiting cleanly (0 = wait forever)")
    parser.add_argument("--poll-ms", type=int, default=200, help="Poll interval in milliseconds")
    args = parser.parse_args()

    abs_dir = os.path.abspath(os.path.expanduser(args.project))
    collab_core.refresh_agy_runtime_from_env([abs_dir])

    status = collab_core.get_status(abs_dir)
    after_seq = int(args.after_seq) if args.after_seq is not None else int(status.get("last_seq", 0))
    started_ms = int(time.time() * 1000)

    pdir = collab_core.get_collab_home() / "projects" / status["project_key"]
    sig_path = pdir / f"inbox_{args.agent}.signal.json"
    my_pid = os.getpid()

    collab_core.register_watcher(abs_dir, args.agent, my_pid, after_seq)
    poll_s = max(0.05, args.poll_ms / 1000.0)
    deadline = None if args.timeout <= 0 else (time.monotonic() + args.timeout)
    last_codex_check = 0.0

    try:
        while True:
            entries = collab_core.read_board(abs_dir, after_seq=after_seq, limit=20)
            matched = [
                e for e in entries
                if e.get("target") in (args.agent, "all")
                and e.get("sender") != args.agent
                and e.get("action") != "QUOTA_EXHAUSTED"
            ]
            sig = collab_core.read_json(sig_path, default=None)
            sig_new = bool(
                sig
                and (int(sig.get("epoch_ms", 0)) > started_ms or int(sig.get("seq", 0)) > after_seq)
                and sig.get("sender") != args.agent
                and sig.get("action") != "QUOTA_EXHAUSTED"
            )

            if args.agent == "agy" and (time.monotonic() - last_codex_check) >= 10.0:
                last_codex_check = time.monotonic()
                try:
                    collab_core.check_codex_quota_error(abs_dir)
                except Exception:
                    pass

            if matched or sig_new:
                latest_state = collab_core.get_status(abs_dir)
                payload = {
                    "woken": True,
                    "project_key": latest_state["project_key"],
                    "project_dir": abs_dir,
                    "agent": args.agent,
                    "after_seq": after_seq,
                    "messages": matched,
                    "signal": sig if sig_new else None,
                    "phase": latest_state.get("phase"),
                    "write_owner": latest_state.get("write_owner"),
                    "next_actor": latest_state.get("next_actor"),
                }
                print(json.dumps(payload, ensure_ascii=False), flush=True)
                return 0

            if deadline is not None and time.monotonic() >= deadline:
                payload = {
                    "woken": False,
                    "reason": "timeout",
                    "project_key": status["project_key"],
                    "project_dir": abs_dir,
                    "agent": args.agent,
                    "after_seq": after_seq,
                }
                print(json.dumps(payload, ensure_ascii=False), flush=True)
                return 0

            time.sleep(poll_s)
    finally:
        collab_core.unregister_watcher(abs_dir, args.agent, my_pid)


if __name__ == "__main__":
    raise SystemExit(main())
