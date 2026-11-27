"""Automated end-to-end verification suite for dual-agent-collab."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
PYTHON_EXE = sys.executable


def _run_py(script: Path, args: list[str], env: dict[str, str], stdin_text: str | None = None, timeout: int = 30):
    return subprocess.run(
        [PYTHON_EXE, str(script)] + args,
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _stop_pid(collab_mod, pid) -> None:
    if not pid:
        return
    if collab_mod.is_pid_alive(pid):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        else:
            try:
                os.kill(int(pid), 15)
            except OSError:
                pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and collab_mod.is_pid_alive(pid):
        time.sleep(0.05)


def run_all_tests() -> None:
    with tempfile.TemporaryDirectory(prefix="dual_collab_test_") as tmp:
        tmp_path = Path(tmp)
        collab_home = tmp_path / "collab_home"
        proj_a = tmp_path / "projA"
        proj_b = tmp_path / "projB"
        proj_c = tmp_path / "projC"
        for p in (proj_a, proj_b, proj_c):
            p.mkdir(parents=True, exist_ok=True)

        os.environ["DUAL_COLLAB_HOME"] = str(collab_home)
        sys.path.insert(0, str(ROOT_DIR))
        import collab_core  # noqa: E402

        env = os.environ.copy()
        env["DUAL_COLLAB_HOME"] = str(collab_home)
        env["DUAL_COLLAB_DISABLE_CODEX_LOG_WATCH"] = "1"

        # ------------------------------------------------------------------
        # Suite 1: 3-project parallel isolation
        # ------------------------------------------------------------------
        res_a = collab_core.init_project(str(proj_a), "Task Alpha", architect="codex", reviewer="agy", executor="codex")
        res_b = collab_core.init_project(str(proj_b), "Task Beta", architect="agy", reviewer="codex", executor="agy")
        res_c = collab_core.init_project(str(proj_c), "Task Gamma", architect="codex", reviewer="agy", executor="agy")

        key_a = res_a["state"]["project_key"]
        key_b = res_b["state"]["project_key"]
        key_c = res_c["state"]["project_key"]
        _assert(len({key_a, key_b, key_c}) == 3, f"Keys collided: {key_a}, {key_b}, {key_c}")

        collab_core.write_plan(str(proj_b), "# Plan Beta v2\nOnly Beta sees this.", author="agy", summary="Beta draft")
        _assert("Only Beta" in collab_core.read_plan(str(proj_b))["content"], "Plan Beta not written")
        _assert("Only Beta" not in collab_core.read_plan(str(proj_a))["content"], "Plan Beta leaked into projA")

        listed = collab_core.list_projects()
        _assert(len(listed) == 3, f"Expected 3 listed projects, got {len(listed)}")
        print("[PASS] Suite 1: 3-project parallel isolation")

        # ------------------------------------------------------------------
        # Suite 2: Autonomous consensus state machine, deadlock & pause/resume
        # ------------------------------------------------------------------
        collab_core.write_plan(str(proj_a), "# Plan Alpha v2\nArchitecture details.", author="codex")
        r1 = collab_core.post_message(str(proj_a), "codex", "PROPOSE", "Initial architecture", auto_wake=False)
        _assert(r1["state"]["phase"] == "CHALLENGING", f"Expected CHALLENGING, got {r1['state']['phase']}")

        r2 = collab_core.post_message(str(proj_a), "agy", "CHALLENGE", "Add retry backoff", auto_wake=False)
        _assert(r2["state"]["phase"] == "REVISING" and r2["state"]["round"] == 1, f"Unexpected state after CHALLENGE: {r2['state']}")

        r3 = collab_core.post_message(str(proj_a), "codex", "REVISE", "Added retry backoff", auto_wake=False)
        _assert(r3["state"]["phase"] == "CHALLENGING", f"Expected CHALLENGING after REVISE, got {r3['state']}")

        r4 = collab_core.post_message(str(proj_a), "agy", "APPROVE", "Looks solid, proceed", auto_wake=False)
        _assert(r4["state"]["phase"] == "EXECUTING", f"Auto-execute failed: {r4['state']['phase']}")
        _assert(r4["state"]["write_owner"] == "codex", f"Expected write_owner=codex, got {r4['state']['write_owner']}")

        # Pause & resume check
        rp = collab_core.pause_project(str(proj_a), by="agy", reason="Hold on")
        _assert(rp["state"]["phase"] == "PAUSED" and rp["state"]["write_owner"] is None, "Pause failed")
        wake_paused = collab_core.wake_peer(str(proj_a), "codex", prompt="should skip")
        _assert(wake_paused.get("skipped") == "paused", f"Paused project still tried to wake: {wake_paused}")
        rr = collab_core.resume_project(str(proj_a), by="agy", note="Resume", wake_peer_flag=False)
        _assert(rr["state"]["phase"] == "EXECUTING" and rr["state"]["write_owner"] == "codex", f"Resume failed: {rr['state']}")

        r5 = collab_core.post_message(str(proj_a), "codex", "HANDOFF", "Implemented & tested", auto_wake=False)
        _assert(r5["state"]["phase"] == "VERIFYING" and r5["state"]["write_owner"] is None, f"Expected VERIFYING: {r5['state']}")

        r6 = collab_core.post_message(str(proj_a), "agy", "APPROVE_IMPL", "Verified", auto_wake=False)
        _assert(r6["state"]["phase"] == "DONE", f"Expected DONE: {r6['state']}")

        # Deadlock guard on projC with max_rounds=2
        collab_core.set_roles(str(proj_c), max_rounds=2)
        collab_core.post_message(str(proj_c), "codex", "PROPOSE", "v1", auto_wake=False)
        collab_core.post_message(str(proj_c), "agy", "CHALLENGE", "c1", auto_wake=False)
        collab_core.post_message(str(proj_c), "codex", "REVISE", "v2", auto_wake=False)
        collab_core.post_message(str(proj_c), "agy", "CHALLENGE", "c2", auto_wake=False)
        collab_core.post_message(str(proj_c), "codex", "REVISE", "v3", auto_wake=False)
        dead = collab_core.post_message(str(proj_c), "agy", "CHALLENGE", "c3 exceeds max_rounds=2", auto_wake=False)
        _assert(dead["state"]["phase"] == "DEADLOCKED", f"Expected DEADLOCKED, got {dead['state']['phase']}")
        print("[PASS] Suite 2: Autonomous state machine, pause/resume, and deadlock guard")

        # ------------------------------------------------------------------
        # Suite 3: Hot watcher wake-up + cross-project isolation
        # ------------------------------------------------------------------
        watcher_proc = subprocess.Popen(
            [PYTHON_EXE, str(ROOT_DIR / "wait_inbox.py"), "--project", str(proj_a), "--agent", "agy", "--timeout", "15"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        # Wait briefly for watcher PID registration
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st_a = collab_core.get_status(str(proj_a))
            if st_a.get("agy_watcher_alive"):
                break
            time.sleep(0.1)
        _assert(collab_core.get_status(str(proj_a)).get("agy_watcher_alive"), "Watcher PID failed to register alive")

        # Post to projB -> projA watcher must stay asleep
        collab_core.post_message(str(proj_b), "codex", "PROPOSE", "Beta update", auto_wake=False)
        time.sleep(0.6)
        _assert(watcher_proc.poll() is None, "projA watcher falsely woke up on projB message!")

        # Post to projA -> projA watcher must wake immediately
        wake_post = collab_core.post_message(str(proj_a), "codex", "COMMENT", "Ping Alpha AGY", target="agy", auto_wake=True)
        _assert(wake_post["wake_results"].get("agy", {}).get("mode") == "hot_watcher", f"Expected hot_watcher wake: {wake_post}")
        out_w, err_w = watcher_proc.communicate(timeout=5)
        _assert(watcher_proc.returncode == 0, f"Watcher failed: rc={watcher_proc.returncode}, err={err_w}")
        woken_json = json.loads(out_w.strip())
        _assert(woken_json.get("woken") is True, f"Unexpected watcher output: {woken_json}")
        _assert(any(m.get("summary") == "Ping Alpha AGY" for m in woken_json.get("messages", [])), f"Missing message in watcher output: {woken_json}")
        print("[PASS] Suite 3: Hot watcher wake-up and cross-project isolation")

        # ------------------------------------------------------------------
        # Suite 4: SessionStart hook + Cold AGY HTTP wake-up
        # ------------------------------------------------------------------
        captured_requests: list[dict] = []

        class MockAGYHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                captured_requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw_body),
                    }
                )
                resp = json.dumps({"conversationId": "conv-woken-999"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), MockAGYHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            hook_env = env.copy()
            hook_env["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{port}"
            hook_env["ANTIGRAVITY_CSRF_TOKEN"] = "secret-test-token"
            hook_env["ANTIGRAVITY_PROJECT_ID"] = "proj-id-123"
            hook_env["ANTIGRAVITY_CONVERSATION_ID"] = "conv-initial-1"
            hook_res = _run_py(
                ROOT_DIR / "agy_session_hook.py",
                [],
                env=hook_env,
                stdin_text=json.dumps({"conversationId": "conv-initial-1", "workspacePaths": [str(proj_a)]}),
            )
            _assert(hook_res.returncode == 0 and hook_res.stdout.strip() == "{}", f"Hook failed: rc={hook_res.returncode}, out={hook_res.stdout!r}")
            _assert(collab_core.get_status(str(proj_a))["bindings"]["agy_conversation_id"] == "conv-initial-1", "Hook did not bind AGY conversation ID")

            # Wait briefly to be sure no watcher is alive for proj_a
            cold_res = collab_core.wake_peer(str(proj_a), "agy", prompt="继续今天的任务")
            _assert(cold_res.get("ok") and cold_res.get("mode") == "agy_http_api", f"Cold AGY wake failed: {cold_res}")
            _assert(cold_res.get("conversation_id") == "conv-woken-999", f"Unexpected conv id: {cold_res}")
            _assert(len(captured_requests) == 1, f"Expected 1 HTTP call, got {len(captured_requests)}")
            req_info = captured_requests[0]
            _assert(req_info["path"] == "/product.v1.ConversationService/CreateConversation", f"Wrong path: {req_info['path']}")
            _assert(req_info["headers"].get("connect-protocol-version") == "1", "Missing Connect-Protocol-Version header")
            _assert(req_info["headers"].get("x-antigravity-csrf-token") == "secret-test-token", "Missing CSRF token header")
            _assert(req_info["body"].get("projectId") == "proj-id-123", f"Wrong projectId: {req_info['body']}")
            _assert("继续今天的任务" in req_info["body"].get("prompt", ""), "Prompt missing in HTTP body")
            _assert(collab_core.get_status(str(proj_a))["bindings"]["agy_conversation_id"] == "conv-woken-999", "State binding not updated after CreateConversation")
        finally:
            server.shutdown()
            server.server_close()
        print("[PASS] Suite 4: SessionStart hook and Cold AGY HTTP wake-up")

        # ------------------------------------------------------------------
        # Suite 5: MCP Server stdio protocol (ndjson + Content-Length framing)
        # ------------------------------------------------------------------
        mcp_proj = tmp_path / "projMCP"
        mcp_proj.mkdir()
        mcp_proc = subprocess.Popen(
            [PYTHON_EXE, str(ROOT_DIR / "mcp_server.py")],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            def send_ndjson(obj: dict) -> dict | None:
                line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
                mcp_proc.stdin.write(line)
                mcp_proc.stdin.flush()
                if obj.get("id") is None:
                    return None
                resp_line = mcp_proc.stdout.readline()
                return json.loads(resp_line.decode("utf-8"))

            r_init = send_ndjson({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            _assert(r_init["result"]["serverInfo"]["name"] == "dual_collab", f"Bad MCP init: {r_init}")
            send_ndjson({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

            r_list = send_ndjson({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = [t["name"] for t in r_list["result"]["tools"]]
            _assert(
                len(tool_names) == 12
                and "collab_delegate_assistant" in tool_names
                and "collab_report_quota" in tool_names
                and "collab_quota_recovered" in tool_names,
                f"Unexpected tools: {tool_names}",
            )

            r_call = send_ndjson(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "collab_init_project",
                        "arguments": {"project_dir": str(mcp_proj), "task": "MCP task"},
                    },
                }
            )
            call_payload = json.loads(r_call["result"]["content"][0]["text"])
            _assert(call_payload.get("ok") is True, f"MCP init_project failed: {call_payload}")

            # Also test Content-Length framing
            lsp_req = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "collab_list_projects", "arguments": {}}}).encode("utf-8")
            mcp_proc.stdin.write(f"Content-Length: {len(lsp_req)}\r\n\r\n".encode("ascii") + lsp_req)
            mcp_proc.stdin.flush()
            hdr = mcp_proc.stdout.readline().decode("ascii").strip()
            _assert(hdr.lower().startswith("content-length:"), f"Expected Content-Length response, got {hdr!r}")
            cl = int(hdr.split(":", 1)[1].strip())
            blank = mcp_proc.stdout.readline()
            body = json.loads(mcp_proc.stdout.read(cl).decode("utf-8"))
            listed_mcp = json.loads(body["result"]["content"][0]["text"])
            _assert(any(p["project_dir"] == os.path.abspath(str(mcp_proj)) for p in listed_mcp["projects"]), "MCP project missing in list")
        finally:
            mcp_proc.stdin.close()
            mcp_proc.wait(timeout=5)
        print("[PASS] Suite 5: MCP stdio JSON-RPC 2.0 (ndjson + Content-Length)")

        # ------------------------------------------------------------------
        # Suite 6: Assistant delegation (async shell + wake_on_done) & tool discovery
        # ------------------------------------------------------------------
        watcher_assist = subprocess.Popen(
            [PYTHON_EXE, str(ROOT_DIR / "wait_inbox.py"), "--project", str(proj_b), "--agent", "codex", "--timeout", "15"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if collab_core.get_status(str(proj_b)).get("codex_watcher_alive"):
                break
            time.sleep(0.1)
        _assert(collab_core.get_status(str(proj_b)).get("codex_watcher_alive"), "Codex watcher failed to register")

        job_res = collab_core.delegate_assistant(
            str(proj_b),
            requested_by="codex",
            task="Print assistant greeting",
            runner="shell",
            shell_cmd=f'"{PYTHON_EXE}" -c "print(\'ASSISTANT_OK\')"',
            async_mode=True,
            wake_on_done=True,
            timeout_sec=30,
        )
        job_id = job_res["job_id"]
        out_a, err_a = watcher_assist.communicate(timeout=10)
        _assert(watcher_assist.returncode == 0, f"Assistant wake failed: rc={watcher_assist.returncode}, err={err_a}")
        woke_a = json.loads(out_a.strip())
        _assert(woke_a.get("woken") is True, f"Assistant did not wake requester: {woke_a}")

        job_stat = collab_core.get_assistant_status(str(proj_b), job_id=job_id)
        _assert(job_stat["job"]["status"] == "done" and "ASSISTANT_OK" in job_stat["output"], f"Unexpected job status: {job_stat}")

        codex_exe = collab_core.find_codex_exe()
        dsh_cmd = collab_core.find_dsh_command()
        if codex_exe is None:
            print("[NOTE] Suite 6: codex binary not found; skipping codex discovery assertion")
        else:
            _assert(Path(codex_exe).is_file(), f"codex.exe path is not a file: {codex_exe}")

        if dsh_cmd is None:
            print("[NOTE] Suite 6: DSH CLI not found; skipping DSH --help check")
        else:
            _assert(len(dsh_cmd) >= 3, f"Unexpected DSH command shape: {dsh_cmd}")
            # Non-destructive DSH headless help smoke test
            dsh_help = subprocess.run(
                dsh_cmd[:-1] + ["--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            _assert(dsh_help.returncode == 0, f"DSH --help failed: rc={dsh_help.returncode}, err={dsh_help.stderr}")
        dsh_label = dsh_cmd[1] if dsh_cmd and len(dsh_cmd) > 1 else "not-found"
        print(f"[PASS] Suite 6: Assistant delegation & tool discovery (codex={codex_exe or 'not-found'}, dsh={dsh_label})")

        # ------------------------------------------------------------------
        # Suite 7: Quota Exhaustion Silent Wait + Watchdog Recovery + AGY Stop Hook
        # ------------------------------------------------------------------
        proj_q = tmp_path / "projQuota"
        proj_q.mkdir()
        collab_core.init_project(str(proj_q), "Task Quota", architect="codex", reviewer="agy", executor="agy")
        collab_core.post_message(str(proj_q), "codex", "PROPOSE", "Draft", auto_wake=False)

        stop_res = _run_py(
            ROOT_DIR / "agy_stop_hook.py",
            [],
            env=env,
            stdin_text=json.dumps(
                {
                    "terminationReason": "ERROR",
                    "error": "HTTP 429 Resource exhausted: quota limit exceeded, try again in 2s",
                    "workspacePaths": [str(proj_a), str(proj_q)],
                }
            ),
        )
        _assert(stop_res.returncode == 0 and stop_res.stdout.strip() == "{}", f"Stop hook failed: rc={stop_res.returncode}, out={stop_res.stdout!r}")
        # Already DONE proj_a must remain DONE; active proj_q must enter QUOTA_WAIT
        _assert(collab_core.get_status(str(proj_a))["phase"] == "DONE", "DONE project should not enter QUOTA_WAIT")
        st_qw_q = collab_core.get_status(str(proj_q))
        _assert(st_qw_q["phase"] == "QUOTA_WAIT" and st_qw_q["quota_wait"]["exhausted_agent"] == "agy", f"Expected AGY QUOTA_WAIT: {st_qw_q}")
        _assert(st_qw_q["write_owner"] is None, "Expected write_owner=None during QUOTA_WAIT")
        wake_skip = collab_core.wake_peer(str(proj_q), "agy", prompt="should skip")
        _assert(wake_skip.get("skipped") == "quota_wait", f"Expected wake skipped during QUOTA_WAIT: {wake_skip}")
        # Clean up spawned watchdog for proj_q before deleting temp dir
        wpid_q = (st_qw_q.get("quota_wait") or {}).get("watchdog_pid")
        collab_core.mark_quota_recovered(str(proj_q), recovered_by="test", wake_agents=False)
        _stop_pid(collab_core, wpid_q)

        # Put proj_b into EXECUTING with write_owner="codex" and test silent wait + watchdog recovery
        collab_core.set_roles(str(proj_b), executor="codex")
        collab_core.post_message(str(proj_b), "agy", "PROPOSE", "Beta proposal", auto_wake=False)
        collab_core.post_message(str(proj_b), "codex", "APPROVE", "Approve beta", auto_wake=False)
        st_b_exec = collab_core.get_status(str(proj_b))
        _assert(st_b_exec["phase"] == "EXECUTING" and st_b_exec["write_owner"] == "codex", f"Expected projB EXECUTING: {st_b_exec}")

        silent_watcher = subprocess.Popen(
            [PYTHON_EXE, str(ROOT_DIR / "wait_inbox.py"), "--project", str(proj_b), "--agent", "agy", "--timeout", "20", "--poll-ms", "100"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if collab_core.get_status(str(proj_b)).get("agy_watcher_alive"):
                break
            time.sleep(0.05)
        _assert(collab_core.get_status(str(proj_b)).get("agy_watcher_alive"), "Silent AGY watcher did not register")

        probe_script = tmp_path / "mock_probe.py"
        probe_script.write_text(
            "import os, sys\n"
            "attempt = int(os.environ.get('DUAL_COLLAB_PROBE_ATTEMPT', '0'))\n"
            "if attempt < 1:\n"
            "    print('HTTP 429 retry-after: 1', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "print('OK')\n",
            encoding="utf-8",
        )
        collab_core.report_quota_exhausted(
            str(proj_b),
            exhausted_agent="codex",
            reason="429 usage limit, retry-after: 1",
            retry_after_sec=1,
            detected_by="test_suite",
            start_watchdog=False,
        )
        time.sleep(0.4)
        _assert(silent_watcher.poll() is None, "Silent AGY watcher woke up prematurely on QUOTA_EXHAUSTED!")

        wd_env = env.copy()
        wd_env["DUAL_COLLAB_PROBE_CMD"] = f'"{PYTHON_EXE}" "{probe_script}"'
        wd_proc = subprocess.Popen(
            [PYTHON_EXE, str(ROOT_DIR / "quota_watchdog.py"), "--project", str(proj_b), "--poll-sec", "0.2"],
            env=wd_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        wd_out, wd_err = wd_proc.communicate(timeout=15)
        _assert(wd_proc.returncode == 0, f"Watchdog failed: rc={wd_proc.returncode}, out={wd_out}, err={wd_err}")
        out_silent, err_silent = silent_watcher.communicate(timeout=5)
        _assert(silent_watcher.returncode == 0, f"Silent watcher failed: rc={silent_watcher.returncode}, err={err_silent}")
        woken_silent = json.loads(out_silent.strip())
        _assert(woken_silent.get("woken") is True, f"Silent watcher was not woken on recovery: {woken_silent}")
        _assert(any(m.get("action") == "QUOTA_RECOVERED" for m in woken_silent.get("messages", [])), f"Missing QUOTA_RECOVERED: {woken_silent}")

        st_b_restored = collab_core.get_status(str(proj_b))
        _assert(
            st_b_restored["phase"] == "EXECUTING"
            and st_b_restored["write_owner"] == "codex"
            and st_b_restored.get("quota_wait") is None,
            f"State was not cleanly restored after quota recovery: {st_b_restored}",
        )

        # Regression check: wall-clock AM/PM parsing & INFO-level Codex Turn error SQLite detection
        sec_at, iso_at = collab_core.parse_retry_after_sec("Turn error: You’ve hit your usage limit. Try again at 1:03 PM.")
        _assert(sec_at > 0 and iso_at is not None, f"Failed to parse wall-clock reset time: {sec_at}, {iso_at}")

        import sqlite3  # noqa: PLC0415

        mock_db = tmp_path / "mock_codex_logs.sqlite"
        con = sqlite3.connect(mock_db)
        try:
            con.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, level TEXT, thread_id TEXT, feedback_log_body TEXT)")
            con.execute(
                "INSERT INTO logs (ts, level, thread_id, feedback_log_body) VALUES (?, ?, ?, ?)",
                (
                    int(time.time()) + 5,
                    "INFO",
                    "thread-info-quota-test",
                    "Turn error: You’ve hit your usage limit. Upgrade to Pro or try again at 1:03 PM.",
                ),
            )
            con.commit()
        finally:
            con.close()

        collab_core.join_project(str(proj_q), "codex", session_id="thread-info-quota-test", wake_peer_on_join=False)
        old_disable = os.environ.pop("DUAL_COLLAB_DISABLE_CODEX_LOG_WATCH", None)
        try:
            sqlite_det = collab_core.check_codex_quota_error(str(proj_q), codex_logs_db=mock_db)
        finally:
            if old_disable is not None:
                os.environ["DUAL_COLLAB_DISABLE_CODEX_LOG_WATCH"] = old_disable
        _assert(
            sqlite_det is not None
            and sqlite_det["state"]["phase"] == "QUOTA_WAIT"
            and sqlite_det["quota_wait"]["exhausted_agent"] == "codex"
            and sqlite_det["quota_wait"]["detected_by"] == "codex_sqlite_log",
            f"INFO-level SQLite quota detection failed: {sqlite_det}",
        )
        wpid_sql = (sqlite_det.get("watchdog") or {}).get("pid") or (sqlite_det["state"].get("quota_wait") or {}).get("watchdog_pid")
        collab_core.mark_quota_recovered(str(proj_q), recovered_by="test", wake_agents=False)
        _stop_pid(collab_core, wpid_sql)

        print("[PASS] Suite 7: Quota exhaustion silent wait, AGY Stop hook, INFO SQLite detect, and watchdog auto-recovery")

        # ------------------------------------------------------------------
        # Suite 8: Live Zero-Touch DSH Headless Assistant End-to-End
        # ------------------------------------------------------------------
        dsh_env = collab_core.build_dsh_env()
        secret_key = dsh_env.get("DEEPSEEK_API_KEY", "")
        if (
            os.environ.get("DUAL_COLLAB_SKIP_LIVE_DSH") == "1"
            or not collab_core.find_dsh_command()
            or not secret_key
        ):
            print("[SKIP] Suite 8: Live DSH skipped or unconfigured")
        else:
            dsh_job = collab_core.delegate_assistant(
                str(proj_a),
                requested_by="agy",
                task="Reply with exactly one token: DSH_ASSISTANT_E2E_OK",
                runner="dsh",
                async_mode=False,
                wake_on_done=False,
                timeout_sec=60,
            )
            _assert(dsh_job.get("ok") is True and dsh_job["job"]["status"] == "done", f"Live DSH job failed: {dsh_job}")
            dsh_out_text = Path(dsh_job["job"]["output_path"]).read_text(encoding="utf-8")
            _assert("DSH_ASSISTANT_E2E_OK" in dsh_out_text, f"Unexpected DSH output: {dsh_out_text!r}")

            # Verify secret API key was never persisted into any artifact or board file
            proj_a_root = collab_home / "projects" / collab_core.compute_project_key(str(proj_a))
            for fp in [
                Path(dsh_job["job"]["output_path"]),
                Path(dsh_job["job"]["stderr_path"]),
                Path(dsh_job["job"]["output_path"]).parent / "job.json",
                Path(dsh_job["job"]["output_path"]).parent / "prompt.txt",
                proj_a_root / "board.jsonl",
                proj_a_root / "state.json",
            ]:
                _assert(secret_key not in fp.read_text(encoding="utf-8", errors="replace"), f"Secret key leaked into {fp}!")
            print("[PASS] Suite 8: Live zero-touch DSH headless assistant E2E (no secret leak)")

    print("ALL 8 DUAL-AGENT-COLLAB TEST SUITES PASSED.")


if __name__ == "__main__":
    run_all_tests()
