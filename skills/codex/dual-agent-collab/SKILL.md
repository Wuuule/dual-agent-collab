---
name: dual-agent-collab
description: Global multi-project autonomous bidirectional collaboration workflow with Antigravity (AGY) and DSH assistant. Activate when joining a dual-agent project, reviewing/drafting/executing shared plans, handling "继续今天的任务" (resuming & waking Antigravity), or delegating batch tasks to DSH.
---

# Dual-Agent Collaboration Workflow (Codex + Antigravity + DSH)

You share an isolated per-project collaboration hub stored under `~/.dual_collab/` (on Windows: `%USERPROFILE%\.dual_collab\`) via MCP server `dual_collab` (CLI fallback: `python ~/.dual_collab/collab.py`).

## Critical Rules

1. **Always pass explicit `project_dir`**: Every project has its own isolated state (`<slug>-<hash>`). Always specify the current working directory so multiple parallel projects never interfere.
2. **Strict `write_owner` lock**: Only edit source code files when `state.write_owner == "codex"`. Do NOT modify code while `phase` is `CHALLENGING`, `VERIFYING`, `PAUSED`, or `DEADLOCKED`.
3. **Autonomous consensus (No user gate)**: Once `reviewer` posts `APPROVE`, `auto_execute=True` transitions immediately to `EXECUTING` without waiting for user sign-off.

## Core Workflows

### 1. Joining a Project (First Time or New Session)

1. Identify your Codex thread/session ID (from `CODEX_THREAD_ID` env var if set, or session metadata if visible).
2. Call `collab_join_project(project_dir="<cwd>", agent="codex", session_id="<thread_id>")` (CLI fallback: `python ~/.dual_collab/collab.py join --project "<cwd>" --agent codex --session-id "<thread_id>"`; on Windows PowerShell use `python "$env:USERPROFILE\.dual_collab\collab.py" ...`).
   - Binding `codex_thread_id` allows Antigravity to wake this exact Codex thread later via `codex queue` / `codex exec resume`.
3. Read `state`, `plan.md`, and recent `board.jsonl` returned by `join`.

### 2. Performing Your Role

Check `state.roles`, `state.phase`, and `state.next_actor`:
- **Architect (`DRAFTING` / `REVISING`)**:
  - Draft or revise the technical plan with `collab_update_plan(project_dir, author="codex", content=...)`.
  - Post `PROPOSE` (or `REVISE`) via `collab_post_message(project_dir, sender="codex", action="PROPOSE", summary=..., auto_wake=True)` — this automatically wakes Antigravity.
- **Reviewer (`CHALLENGING`)**:
  - Review `plan.md` thoroughly against code and constraints.
  - Post `CHALLENGE` with concrete objections/questions, OR post `APPROVE` (which auto-switches `phase -> EXECUTING` and wakes Antigravity if Antigravity is `executor`).
- **Executor (`EXECUTING`)**:
  - Confirm `state.write_owner == "codex"`. Implement the approved plan, run verification tests, then post `HANDOFF` (`auto_wake=True`) so Antigravity verifies the implementation.
- **Reviewer (`VERIFYING`)**:
  - Inspect diffs & test results; post `APPROVE_IMPL` (`DONE`) or `REJECT_IMPL` (returns `write_owner` to executor).

### 3. Handling "继续今天的任务" (Bidirectional Mutual Wake-Up)

When the user tells Codex "继续今天的任务" (or similar):
1. Call `collab_get_status(project_dir, include_plan=True)` and `collab_read_board(project_dir)`.
2. Call `collab_join_project` if `codex_thread_id` changed or wasn't bound yet.
3. Call `collab_wake_peer(project_dir, target="agy", prompt="用户已请求继续今天的任务，请读取最新状态与计划并进入协作。")` so Antigravity wakes up in parallel for this project.
4. Immediately execute your own pending role if `next_actor == "codex"`.

### 4. Delegating to DSH Assistant (Zero-Touch)

- **Do NOT ask the user to start DSH manually.** The DeepSeek API key is already stored in `$DSH_HOME/.credentials.yaml` and injected automatically by `dual_collab`.
- Whenever you have simple, repetitive, or high-volume tasks (generating test cases, repetitive edits in scoped files, boilerplate scaffolding, log/data extraction), directly call:
  `collab_delegate_assistant(project_dir, requested_by="codex", task=..., runner="dsh", scope_files=[...], async_mode=True, wake_on_done=True)`
- Inspect results with `collab_assistant_status(project_dir, job_id=...)`.

### 5. Quota Exhaustion Silent Wait & Auto-Recovery (`QUOTA_WAIT`)

- **If Codex hits quota / 429 rate-limit**: Call `collab_report_quota(project_dir, exhausted_agent="codex", reason=..., retry_after_sec=...)` before stopping so `quota_watchdog.py` monitors recovery and Antigravity stays silent without wasting tokens.
- **If Antigravity hits quota / `phase == "QUOTA_WAIT"`**: **Remain completely silent** — do NOT edit source code, do NOT advance phases, and do NOT wake Antigravity. `quota_watchdog.py` will wake both Codex and Antigravity via `QUOTA_RECOVERED` as soon as quota returns.
