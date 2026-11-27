"""Antigravity SessionStart lifecycle hook: syncs live LS address and conversation/workspace bindings."""

from __future__ import annotations

import json
import os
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

        conv_id = str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip() or None
        ws_paths: list[str] = []
        raw_ws = payload.get("workspacePaths")
        if isinstance(raw_ws, list):
            ws_paths.extend(str(p) for p in raw_ws if p)
        if payload.get("cwd"):
            ws_paths.append(str(payload["cwd"]))

        collab_core.refresh_agy_runtime_from_env(workspace_paths=ws_paths, conversation_id=conv_id)

        # If any active workspace is already a registered collab project, keep its AGY binding fresh
        home = collab_core.ensure_home_dirs()
        reg = collab_core.read_json(home / "registry.json", default={}) or {}
        proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip() or None
        for ws in ws_paths:
            key = collab_core.compute_project_key(ws)
            if key in reg:
                pdir = home / "projects" / key
                if (pdir / "state.json").exists():
                    with collab_core.FileLock(pdir / ".lock"):
                        st = collab_core.read_json(pdir / "state.json")
                        bindings = st.setdefault("bindings", {})
                        changed = False
                        if conv_id and bindings.get("agy_conversation_id") != conv_id:
                            bindings["agy_conversation_id"] = conv_id
                            changed = True
                        if proj_id and bindings.get("agy_project_id") != proj_id:
                            bindings["agy_project_id"] = proj_id
                            changed = True
                        if changed:
                            st["updated_at"] = collab_core.utc_now_iso()
                            collab_core.atomic_write_json(pdir / "state.json", st)
    except Exception:
        # Hook contract: never crash session startup
        pass

    print("{}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
