"""Pure-stdlib MCP stdio JSON-RPC 2.0 server for dual-agent-collab."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_core  # noqa: E402

SERVER_INFO = {"name": "dual_collab", "version": "1.0.0"}
SUPPORTED_PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "collab_list_projects",
        "description": "List all registered dual-agent-collab projects and their live states/phases/roles.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_init_project",
        "description": "Initialize or update a dual-agent-collab project workflow (autonomous consensus, no user gate).",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "task"],
            "properties": {
                "project_dir": {"type": "string"},
                "task": {"type": "string"},
                "architect": {"type": "string", "enum": ["agy", "codex"], "default": "codex"},
                "reviewer": {"type": "string", "enum": ["agy", "codex"], "default": "agy"},
                "executor": {"type": "string", "enum": ["agy", "codex"], "default": "codex"},
                "max_rounds": {"type": "integer", "default": 5},
                "auto_execute": {"type": "boolean", "default": True},
                "init_by": {"type": "string", "enum": ["agy", "codex"], "default": "agy"},
                "force": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "collab_join_project",
        "description": "Bind the current Antigravity or Codex session/thread ID to an initialized project.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "agent"],
            "properties": {
                "project_dir": {"type": "string"},
                "agent": {"type": "string", "enum": ["agy", "codex"]},
                "session_id": {"type": "string"},
                "project_id": {"type": "string"},
                "wake_peer_on_join": {"type": "boolean", "default": False},
                "note": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "collab_get_status",
        "description": "Get live state, role bindings, write_owner, watcher status, and recent board entries for a project.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir"],
            "properties": {
                "project_dir": {"type": "string"},
                "include_plan": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "collab_read_board",
        "description": "Read structured collaboration messages from board.jsonl.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir"],
            "properties": {
                "project_dir": {"type": "string"},
                "after_seq": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "collab_update_plan",
        "description": "Write or update the shared plan.md (creating a versioned snapshot in plan_history/).",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "author", "content"],
            "properties": {
                "project_dir": {"type": "string"},
                "author": {"type": "string", "enum": ["agy", "codex"]},
                "content": {"type": "string"},
                "summary": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "collab_post_message",
        "description": "Post a workflow message (PROPOSE, CHALLENGE, REVISE, APPROVE, HANDOFF, APPROVE_IMPL, REJECT_IMPL, COMMENT, PAUSE, RESUME) and optionally wake the peer.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "sender", "action", "summary"],
            "properties": {
                "project_dir": {"type": "string"},
                "sender": {"type": "string", "enum": ["agy", "codex", "user"]},
                "action": {
                    "type": "string",
                    "enum": [
                        "PROPOSE",
                        "CHALLENGE",
                        "REJECT",
                        "REVISE",
                        "APPROVE",
                        "HANDOFF",
                        "APPROVE_IMPL",
                        "REJECT_IMPL",
                        "COMMENT",
                        "STATUS",
                        "PAUSE",
                        "RESUME",
                    ],
                },
                "summary": {"type": "string"},
                "target": {"type": "string", "enum": ["agy", "codex", "all"]},
                "details": {"type": "string", "default": ""},
                "artifacts": {"type": "array", "items": {"type": "string"}},
                "auto_wake": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "collab_wake_peer",
        "description": "Wake the peer agent (agy or codex) for a specific project (hot watcher first, cold API/CLI fallback).",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "target"],
            "properties": {
                "project_dir": {"type": "string"},
                "target": {"type": "string", "enum": ["agy", "codex"]},
                "prompt": {"type": "string", "default": ""},
                "allow_spawn": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "collab_delegate_assistant",
        "description": "Delegate a simple or high-volume task to the Assistant worker (DSH DeepSeek headless CLI or shell), async or sync.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "requested_by", "task"],
            "properties": {
                "project_dir": {"type": "string"},
                "requested_by": {"type": "string", "enum": ["agy", "codex"]},
                "task": {"type": "string"},
                "runner": {"type": "string", "enum": ["dsh", "shell"], "default": "dsh"},
                "scope_files": {"type": "array", "items": {"type": "string"}},
                "shell_cmd": {"type": "string"},
                "async_mode": {"type": "boolean", "default": True},
                "wake_on_done": {"type": "boolean", "default": True},
                "timeout_sec": {"type": "integer", "default": 600},
            },
        },
    },
    {
        "name": "collab_assistant_status",
        "description": "Check assistant worker jobs status and read output.md for a job.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir"],
            "properties": {
                "project_dir": {"type": "string"},
                "job_id": {"type": "string"},
            },
        },
    },
    {
        "name": "collab_report_quota",
        "description": "Report quota/rate-limit exhaustion for agy or codex, enter silent QUOTA_WAIT (keeping peer silent), and start quota_watchdog.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir", "exhausted_agent"],
            "properties": {
                "project_dir": {"type": "string"},
                "exhausted_agent": {"type": "string", "enum": ["agy", "codex"]},
                "reason": {"type": "string", "default": ""},
                "retry_after_sec": {"type": "integer"},
                "reset_at": {"type": "string"},
                "start_watchdog": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "collab_quota_recovered",
        "description": "Mark quota recovered, restore the previous phase and write_owner, and wake both agents.",
        "inputSchema": {
            "type": "object",
            "required": ["project_dir"],
            "properties": {
                "project_dir": {"type": "string"},
                "recovered_by": {"type": "string", "default": "agent"},
                "note": {"type": "string", "default": ""},
                "wake_agents": {"type": "boolean", "default": True},
            },
        },
    },
]


def _dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    collab_core.refresh_agy_runtime_from_env()
    if name == "collab_list_projects":
        return {"ok": True, "projects": collab_core.list_projects()}
    if name == "collab_init_project":
        return collab_core.init_project(
            args["project_dir"],
            task=args["task"],
            architect=args.get("architect", "codex"),
            reviewer=args.get("reviewer", "agy"),
            executor=args.get("executor", "codex"),
            max_rounds=args.get("max_rounds", 5),
            auto_execute=args.get("auto_execute", True),
            init_by=args.get("init_by", "agy"),
            force=args.get("force", False),
        )
    if name == "collab_join_project":
        return collab_core.join_project(
            args["project_dir"],
            agent=args["agent"],
            session_id=args.get("session_id"),
            project_id=args.get("project_id"),
            wake_peer_on_join=args.get("wake_peer_on_join", False),
            note=args.get("note", ""),
        )
    if name == "collab_get_status":
        res = collab_core.get_status(args["project_dir"])
        if args.get("include_plan"):
            res["plan"] = collab_core.read_plan(args["project_dir"])
        return res
    if name == "collab_read_board":
        return {
            "ok": True,
            "entries": collab_core.read_board(
                args["project_dir"],
                after_seq=args.get("after_seq", 0),
                limit=args.get("limit", 50),
            ),
        }
    if name == "collab_update_plan":
        return collab_core.write_plan(
            args["project_dir"],
            content=args["content"],
            author=args["author"],
            summary=args.get("summary", ""),
        )
    if name == "collab_post_message":
        return collab_core.post_message(
            args["project_dir"],
            sender=args["sender"],
            action=args["action"],
            summary=args["summary"],
            target=args.get("target"),
            details=args.get("details", ""),
            artifacts=args.get("artifacts"),
            auto_wake=args.get("auto_wake", True),
        )
    if name == "collab_wake_peer":
        return collab_core.wake_peer(
            args["project_dir"],
            target=args["target"],
            prompt=args.get("prompt", ""),
            allow_spawn=args.get("allow_spawn", False),
        )
    if name == "collab_delegate_assistant":
        return collab_core.delegate_assistant(
            args["project_dir"],
            requested_by=args["requested_by"],
            task=args["task"],
            runner=args.get("runner", "dsh"),
            scope_files=args.get("scope_files"),
            shell_cmd=args.get("shell_cmd"),
            async_mode=args.get("async_mode", True),
            wake_on_done=args.get("wake_on_done", True),
            timeout_sec=args.get("timeout_sec", 600),
        )
    if name == "collab_assistant_status":
        return collab_core.get_assistant_status(args["project_dir"], job_id=args.get("job_id"))
    if name == "collab_report_quota":
        return collab_core.report_quota_exhausted(
            args["project_dir"],
            exhausted_agent=args["exhausted_agent"],
            reason=args.get("reason", ""),
            retry_after_sec=args.get("retry_after_sec"),
            reset_at=args.get("reset_at"),
            detected_by="mcp_tool",
            start_watchdog=args.get("start_watchdog", True),
        )
    if name == "collab_quota_recovered":
        return collab_core.mark_quota_recovered(
            args["project_dir"],
            recovered_by=args.get("recovered_by", "agent"),
            note=args.get("note", ""),
            wake_agents=args.get("wake_agents", True),
        )
    raise ValueError(f"Unknown tool: {name}")


def _read_message(stream: Any) -> tuple[Optional[dict[str, Any]], str]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC message."""
    while True:
        line_bytes = stream.readline()
        if not line_bytes:
            return None, "ndjson"
        stripped = line_bytes.strip()
        if not stripped:
            continue

        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except ValueError as exc:
                raise ValueError(f"Invalid Content-Length header: {stripped!r}") from exc
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"

        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_message(stream: Any, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def _handle_request(req: dict[str, Any]) -> Optional[dict[str, Any]]:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            res = _dispatch_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer

    while True:
        try:
            msg, framing = _read_message(in_stream)
        except Exception as exc:
            sys.stderr.write(f"[dual_collab mcp] parse error: {exc}\n")
            sys.stderr.flush()
            continue

        if msg is None:
            break

        try:
            resp = _handle_request(msg)
            if resp is not None:
                _write_message(out_stream, resp, framing)
        except Exception as exc:
            sys.stderr.write(f"[dual_collab mcp] handle error: {exc}\n")
            sys.stderr.flush()
            if msg.get("id") is not None:
                _write_message(
                    out_stream,
                    {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": str(exc)}},
                    framing,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
