"""Detached background runner entrypoint for DSH / shell assistant jobs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_core  # noqa: E402


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Run a dual-agent-collab assistant job.")
    parser.add_argument("--project", required=True, help="Target project directory")
    parser.add_argument("--job", required=True, help="Assistant job ID")
    args = parser.parse_args()

    result = collab_core.run_assistant_job(args.project, args.job)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
