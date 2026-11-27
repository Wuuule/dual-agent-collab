---
name: dual-agent-collab
description: >-
  Global multi-project autonomous bidirectional collaboration workflow between Antigravity (AGY),
  Codex, and the DSH assistant worker. Use whenever the user asks to collaborate with Codex on a
  project, invite Codex into a project, assign architect/reviewer/executor roles, resume dual-agent
  work ("继续今天的任务"), run multiple projects in parallel under isolated collab boards, or
  delegate tedious high-volume work to DSH assistant.
---

# Dual-Agent Collaboration Workflow (Antigravity + Codex + DSH)

You share a global, per-project-isolated coordination hub at `~/.dual_collab/` (on Windows: `%USERPROFILE%\.dual_collab\`) — `mcp` server: `dual_collab`, CLI: `python ~/.dual_collab/collab.py`.

## Critical Rules

1. **Always scope by explicit `project_dir`**: Pass the current project root directory (e.g. the open workspace folder) on every MCP or CLI call so parallel projects never mix.
2. **Respect `write_owner`**: Only edit project source code when `state.write_owner == "agy"` (or when you explicitly confirm with Codex first). Never edit code during `CHALLENGING` or `VERIFYING`.
3. **Autonomous consensus (No user gate)**: When `reviewer` posts `APPROVE`, state transitions automatically to `EXECUTING` (`auto_execute=True`) without pausing for user confirmation. Keep debating cleanly until `APPROVE` or `max_rounds` (`DEADLOCKED`).
4. **Never leak secrets**: Never write `ANTIGRAVITY_CSRF_TOKEN` or `~/.dual_collab/runtime/agy_server.json` contents into project files or board messages.

## Quick Procedures

### A. Starting a New Project & Inviting Codex

1. Call `collab_init_project` (or `collab.py init`) with:
   - `project_dir`: current workspace root
   - `task`: user's task description
   - `architect` / `reviewer` / `executor`: default `"codex"` / `"agy"` / `"codex"` (or match user's assignment)
   - `init_by`: `"agy"`
2. Output the returned `invite_prompt` cleanly to the user so they can paste it into Codex (once Codex joins with `codex_thread_id`, subsequent turns auto-wake bidirectionally).
3. Immediately start a zero-token background inbox watcher via `run_command` (`WaitMsBeforeAsync: 500`, `IsDaemon: false`, `NotificationTimeoutSeconds: 3600`):
   ```powershell
   # Windows PowerShell (hub lives at %USERPROFILE%\.dual_collab\)
   # macOS/Linux: python ~/.dual_collab/wait_inbox.py --project "<project_dir>" --agent agy --timeout 3600
   python "$env:USERPROFILE\.dual_collab\wait_inbox.py" --project "<project_dir>" --agent agy --timeout 3600
   ```
   Wait reactively (stop calling tools once waiting for Codex's turn).

### B. Handling Peer Turns (Draft / Challenge / Revise / Execute / Verify)

- On every wake-up or turn start, call `collab_get_status(project_dir, include_plan=True)` and `collab_read_board(project_dir)`.
- **If `agy` is `architect` (`DRAFTING` / `REVISING`)**:
  - Update `plan.md` via `collab_update_plan(project_dir, author="agy", content=...)`.
  - Post `PROPOSE` (or `REVISE`) via `collab_post_message(project_dir, sender="agy", action="PROPOSE", summary=..., auto_wake=True)`.
  - Re-arm `wait_inbox.py` as a background task.
- **If `agy` is `reviewer` (`CHALLENGING`)**:
  - Critically inspect `plan.md` against project code/requirements.
  - Either post `CHALLENGE` (specific gaps & concrete questions) OR `APPROVE` (automatically switches `phase -> EXECUTING`, `write_owner -> executor` and wakes Codex).
  - Re-arm `wait_inbox.py`.
- **If `agy` is `executor` (`EXECUTING`)**:
  - Verify `write_owner == "agy"`, implement & test changes, then post `HANDOFF` (`auto_wake=True`) and re-arm `wait_inbox.py` for review.
- **If `agy` is `reviewer` (`VERIFYING`)**:
  - Run tests / inspect diffs; post `APPROVE_IMPL` (`DONE`) or `REJECT_IMPL` (back to `EXECUTING`).

### C. Resuming Work ("继续今天的任务")

When the user says "继续今天的任务" (or similar):
1. Call `collab_get_status(project_dir, include_plan=True)` and `collab_read_board(project_dir)`.
2. Call `collab_wake_peer(project_dir, target="codex", prompt=...)` so Codex is also woken for this project immediately.
3. Continue your own active role (`next_actor == "agy"`) or arm `wait_inbox.py` if awaiting Codex.

### D. Delegating Simple High-Volume Tasks to DSH Assistant (Zero-Touch)

- **Do NOT wait for the user to start DSH manually.** The DeepSeek API key is already configured in `$DSH_HOME/.credentials.yaml` and automatically loaded by `dual_collab`.
- Whenever tedious, repetitive, or high-volume work comes up (boilerplate generation, batch refactors in scoped files, repetitive unit tests, log scanning/summarization), proactively invoke:
  `collab_delegate_assistant(project_dir, requested_by="agy", task=..., runner="dsh", scope_files=[...], async_mode=True, wake_on_done=True)`
- Check progress/results with `collab_assistant_status`.

### E. Quota Exhaustion Silent Wait & Auto-Recovery (`QUOTA_WAIT`)

- When either Antigravity or Codex runs out of quota / hits rate limits:
  - Antigravity's `Stop` hook (`agy_stop_hook.py`) or `collab_report_quota` automatically transitions the project to `QUOTA_WAIT`, clears `write_owner`, and starts `quota_watchdog.py` (zero-token background monitor).
  - Waiter (`wait_inbox.py`) also watches Codex's logs for rate-limit errors while Antigravity is sleeping.
- **Silent Peer Rule**: If `phase == "QUOTA_WAIT"` (or you receive notice that Codex exhausted quota), **stay completely silent** — do NOT advance tasks, edit files, or wake Codex. Keep `wait_inbox.py` armed (zero tokens) and exit cleanly until `QUOTA_RECOVERED` wakes both agents to resume the exact interrupted `prev_phase` and `write_owner`.

### F. Multi-Project Overview & Pause

- Use `collab_list_projects()` to inspect all active parallel projects at once.
- Use `collab_post_message(..., action="PAUSE")` to halt an active loop safely.
