"""Antigravity Stop hook: enters silent QUOTA_WAIT automatically when AGY hits quota/token limit."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_core  # noqa: E402


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}

        term_reason = str(payload.get("terminationReason") or "").strip()
        error_msg = str(payload.get("error") or "").strip()

        quota_hit = (
            term_reason == "MAX_TOKEN_BUDGET_EXCEEDED"
            or (term_reason == "ERROR" and collab_core.is_quota_error_text(error_msg))
            or collab_core.is_quota_error_text(error_msg)
        )
        if quota_hit:
            ws_paths: list[str] = []
            raw_ws = payload.get("workspacePaths")
            if isinstance(raw_ws, list):
                ws_paths.extend(str(p) for p in raw_ws if p)
            if payload.get("cwd"):
                ws_paths.append(str(payload["cwd"]))

            home = collab_core.ensure_home_dirs()
            reg = collab_core.read_json(home / "registry.json", default={}) or {}
            seen: set[str] = set()
            for ws in ws_paths:
                key = collab_core.compute_project_key(ws)
                if key in seen or key not in reg:
                    continue
                seen.add(key)
                pdir = home / "projects" / key
                st = collab_core.read_json(pdir / "state.json")
                if not st or st.get("phase") in ("DONE", "PAUSED"):
                    continue
                collab_core.report_quota_exhausted(
                    ws,
                    exhausted_agent="agy",
                    reason=error_msg or term_reason,
                    detected_by="agy_stop_hook",
                    start_watchdog=True,
                )
    except Exception:
        # Fail-open contract: never block normal agent termination
        pass

    print("{}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
