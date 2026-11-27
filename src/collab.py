"""CLI interface for dual-agent-collab workflow."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_core  # noqa: E402


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    collab_core.refresh_agy_runtime_from_env()

    parser = argparse.ArgumentParser(description="dual-agent-collab CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("projects", help="List all registered collaboration projects")

    p_init = sub.add_parser("init", help="Initialize or update a project collaboration workflow")
    p_init.add_argument("--project", required=True)
    p_init.add_argument("--task", required=True)
    p_init.add_argument("--architect", default="codex", choices=["agy", "codex"])
    p_init.add_argument("--reviewer", default="agy", choices=["agy", "codex"])
    p_init.add_argument("--executor", default="codex", choices=["agy", "codex"])
    p_init.add_argument("--max-rounds", type=int, default=5)
    p_init.add_argument("--no-auto-execute", action="store_true")
    p_init.add_argument("--init-by", default="agy", choices=["agy", "codex"])
    p_init.add_argument("--force", action="store_true")

    p_join = sub.add_parser("join", help="Join a project and bind session/thread ID")
    p_join.add_argument("--project", required=True)
    p_join.add_argument("--agent", required=True, choices=["agy", "codex"])
    p_join.add_argument("--session-id", default=None)
    p_join.add_argument("--project-id", default=None)
    p_join.add_argument("--wake-peer", action="store_true")
    p_join.add_argument("--note", default="")

    p_roles = sub.add_parser("roles", help="Update project roles")
    p_roles.add_argument("--project", required=True)
    p_roles.add_argument("--architect", choices=["agy", "codex"])
    p_roles.add_argument("--reviewer", choices=["agy", "codex"])
    p_roles.add_argument("--executor", choices=["agy", "codex"])
    p_roles.add_argument("--max-rounds", type=int)
    p_roles.add_argument("--by", default="agy", choices=["agy", "codex"])

    p_status = sub.add_parser("status", help="Get project status")
    p_status.add_argument("--project", required=True)

    p_board = sub.add_parser("board", help="Read board messages")
    p_board.add_argument("--project", required=True)
    p_board.add_argument("--after-seq", type=int, default=0)
    p_board.add_argument("--limit", type=int, default=50)

    p_pread = sub.add_parser("plan-read", help="Read current plan.md")
    p_pread.add_argument("--project", required=True)

    p_pwrite = sub.add_parser("plan-write", help="Update plan.md")
    p_pwrite.add_argument("--project", required=True)
    p_pwrite.add_argument("--author", required=True, choices=["agy", "codex"])
    p_pwrite.add_argument("--file", default=None, help="Read plan content from file")
    p_pwrite.add_argument("--content", default=None, help="Inline plan content")
    p_pwrite.add_argument("--summary", default="")

    p_post = sub.add_parser("post", help="Post a structured message to board")
    p_post.add_argument("--project", required=True)
    p_post.add_argument("--sender", required=True, choices=["agy", "codex", "user", "assistant"])
    p_post.add_argument("--action", required=True)
    p_post.add_argument("--summary", required=True)
    p_post.add_argument("--target", default=None)
    p_post.add_argument("--details", default="")
    p_post.add_argument("--artifacts", nargs="*", default=[])
    p_post.add_argument("--no-wake", action="store_true")

    p_wake = sub.add_parser("wake", help="Wake peer agent for a project")
    p_wake.add_argument("--project", required=True)
    p_wake.add_argument("--target", required=True, choices=["agy", "codex"])
    p_wake.add_argument("--prompt", default="")
    p_wake.add_argument("--allow-spawn", action="store_true")

    p_arun = sub.add_parser("assistant-run", help="Delegate task to DSH or shell assistant")
    p_arun.add_argument("--project", required=True)
    p_arun.add_argument("--by", required=True, choices=["agy", "codex"])
    p_arun.add_argument("--task", required=True)
    p_arun.add_argument("--runner", default="dsh", choices=["dsh", "shell"])
    p_arun.add_argument("--scope", nargs="*", default=[])
    p_arun.add_argument("--shell-cmd", default=None)
    p_arun.add_argument("--sync", action="store_true")
    p_arun.add_argument("--no-wake", action="store_true")
    p_arun.add_argument("--timeout", type=int, default=600)

    p_astat = sub.add_parser("assistant-status", help="Inspect assistant jobs")
    p_astat.add_argument("--project", required=True)
    p_astat.add_argument("--job-id", default=None)

    p_pause = sub.add_parser("pause", help="Pause project workflow")
    p_pause.add_argument("--project", required=True)
    p_pause.add_argument("--by", default="agy")
    p_pause.add_argument("--reason", default="")

    p_resume = sub.add_parser("resume", help="Resume project workflow")
    p_resume.add_argument("--project", required=True)
    p_resume.add_argument("--by", default="agy")
    p_resume.add_argument("--note", default="")
    p_resume.add_argument("--no-wake", action="store_true")

    p_qwait = sub.add_parser("quota-wait", help="Report quota exhaustion and enter silent QUOTA_WAIT")
    p_qwait.add_argument("--project", required=True)
    p_qwait.add_argument("--agent", required=True, choices=["agy", "codex"])
    p_qwait.add_argument("--reason", default="quota_exhausted")
    p_qwait.add_argument("--retry-after", type=int, default=None)
    p_qwait.add_argument("--reset-at", default=None)
    p_qwait.add_argument("--no-watchdog", action="store_true")

    p_qrec = sub.add_parser("quota-recovered", help="Mark quota recovered and wake silent peer + exhausted agent")
    p_qrec.add_argument("--project", required=True)
    p_qrec.add_argument("--by", default="watchdog")
    p_qrec.add_argument("--note", default="")
    p_qrec.add_argument("--no-wake", action="store_true")

    args = parser.parse_args()

    if args.cmd == "projects":
        _print_json({"ok": True, "projects": collab_core.list_projects()})
    elif args.cmd == "init":
        _print_json(
            collab_core.init_project(
                args.project,
                task=args.task,
                architect=args.architect,
                reviewer=args.reviewer,
                executor=args.executor,
                max_rounds=args.max_rounds,
                auto_execute=not args.no_auto_execute,
                init_by=args.init_by,
                force=args.force,
            )
        )
    elif args.cmd == "join":
        _print_json(
            collab_core.join_project(
                args.project,
                agent=args.agent,
                session_id=args.session_id,
                project_id=args.project_id,
                wake_peer_on_join=args.wake_peer,
                note=args.note,
            )
        )
    elif args.cmd == "roles":
        _print_json(
            collab_core.set_roles(
                args.project,
                architect=args.architect,
                reviewer=args.reviewer,
                executor=args.executor,
                max_rounds=args.max_rounds,
                by=args.by,
            )
        )
    elif args.cmd == "status":
        _print_json(collab_core.get_status(args.project))
    elif args.cmd == "board":
        _print_json({"ok": True, "entries": collab_core.read_board(args.project, args.after_seq, args.limit)})
    elif args.cmd == "plan-read":
        _print_json(collab_core.read_plan(args.project))
    elif args.cmd == "plan-write":
        if args.file:
            text = Path(args.file).read_text(encoding="utf-8")
        elif args.content is not None:
            text = args.content
        else:
            text = sys.stdin.read()
        _print_json(collab_core.write_plan(args.project, text, author=args.author, summary=args.summary))
    elif args.cmd == "post":
        _print_json(
            collab_core.post_message(
                args.project,
                sender=args.sender,
                action=args.action,
                summary=args.summary,
                target=args.target,
                details=args.details,
                artifacts=args.artifacts,
                auto_wake=not args.no_wake,
            )
        )
    elif args.cmd == "wake":
        _print_json(
            collab_core.wake_peer(
                args.project,
                target=args.target,
                prompt=args.prompt,
                allow_spawn=args.allow_spawn,
            )
        )
    elif args.cmd == "assistant-run":
        _print_json(
            collab_core.delegate_assistant(
                args.project,
                requested_by=args.by,
                task=args.task,
                runner=args.runner,
                scope_files=args.scope,
                shell_cmd=args.shell_cmd,
                async_mode=not args.sync,
                wake_on_done=not args.no_wake,
                timeout_sec=args.timeout,
            )
        )
    elif args.cmd == "assistant-status":
        _print_json(collab_core.get_assistant_status(args.project, job_id=args.job_id))
    elif args.cmd == "pause":
        _print_json(collab_core.pause_project(args.project, by=args.by, reason=args.reason))
    elif args.cmd == "resume":
        _print_json(
            collab_core.resume_project(
                args.project,
                by=args.by,
                note=args.note,
                wake_peer_flag=not args.no_wake,
            )
        )
    elif args.cmd == "quota-wait":
        _print_json(
            collab_core.report_quota_exhausted(
                args.project,
                exhausted_agent=args.agent,
                reason=args.reason,
                retry_after_sec=args.retry_after,
                reset_at=args.reset_at,
                detected_by="cli",
                start_watchdog=not args.no_watchdog,
            )
        )
    elif args.cmd == "quota-recovered":
        _print_json(
            collab_core.mark_quota_recovered(
                args.project,
                recovered_by=args.by,
                note=args.note,
                wake_agents=not args.no_wake,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
