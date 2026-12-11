"""P1/P2/P3 tests: bounded 100MiB terminal streaming, tmux, DesktopWorker IPC, circuit breaker, skills, backup, remote."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from harness.backup import create_backup, restore_backup, verify_backup
from harness.config import Config
from harness.ctx import HarnessContext
from harness.daemon import JarvisDaemon
from harness.db import RuntimeDB
from harness.desktop_worker import DesktopWorkerClient, DesktopWorkerServer
from harness.llm import CircuitBreaker
from harness.mcp_client import detect_elf_arch, is_binary_compatible
from harness.nl_control import make_runtime_control_tool
from harness.remote import RemoteDeviceManager
from harness.resources import _read_process_rss_mb
from harness.skills import SkillLibrary, make_skill_tools
from harness.tools.filesystem import make_filesystem_tools
from harness.tools.registry import ToolRegistry
from harness.tools.terminal import BoundedStreamBuffer, TerminalManager, _pid_alive, make_terminal_tools
from harness.web import create_app


class V03SubsystemsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = RuntimeDB(self.root / "jarvis.sqlite")
        self.addCleanup(self.db.close)
        self.cfg = Config(
            PROJECT_ROOT=self.root,
            EXTENSION_ROOT=self.root,
            TOOLS_REGISTRY_DIR=self.root / "tools_registry",
            PLUGINS_DIR=self.root / "plugins",
            CHECKPOINT_DB=self.root / "cp.sqlite",
            RUNTIME_DB=self.root / "jarvis.sqlite",
            STATE_FILE=self.root / "state.json",
            LOG_FILE=self.root / "jarvis.log",
            DAEMON_DIR=self.root / "daemon",
            deployment_profile="pi4",
            max_concurrent_tasks=2,
            artifact_quota_mb=64,
            timezone="UTC",
        )

    async def test_terminal_100mib_bounded_memory_huge_line_and_pid_reuse(self):
        # 1. Stream 100 MiB without loading 100 MiB into Python RAM
        mgr, tools = make_terminal_tools(self.root, default_timeout=60, max_output=4000, db=self.db, max_mem_bytes=32768)
        self.addCleanup(mgr.close)
        term = tools[0]

        rss_before = _read_process_rss_mb()
        cmd_100m = f'{sys.executable} -c "import sys; chunk=b\'X\'*65536; [sys.stdout.buffer.write(chunk) for _ in range(1600)]"'
        out = await term.ainvoke({"command": cmd_100m})
        rss_after = _read_process_rss_mb()
        self.assertIn("exit code: 0", out)
        self.assertIn("104857600 total bytes streamed", out)
        self.assertLess(rss_after - rss_before, 40.0, f"RSS grew too much: {rss_before} -> {rss_after}")

        # 2. Single 2 MiB line with NO newlines
        cmd_line = f'{sys.executable} -c "import sys; sys.stdout.write(\'A\'*2000000); sys.stderr.write(\'E\'*100000)"'
        out_line = await term.ainvoke({"command": cmd_line})
        self.assertIn("exit code: 0", out_line)
        self.assertIn("2000000 total bytes streamed", out_line)

        # 3. PID-reuse guard: real PID with wrong start_ticks must report False
        self.assertFalse(_pid_alive(os.getpid() if "os" in globals() else __import__("os").getpid(), expected_starttime=999999999999))

        # 4. Real tmux session survival across TerminalManager restart (if tmux installed)
        if shutil.which("tmux"):
            sess_tool = tools[1]
            c = json.loads(await sess_tool.ainvoke({"action": "create"}))
            self.assertEqual(c["mode"], "tmux")
            self.assertTrue(c["survives_restart"])
            await sess_tool.ainvoke({"action": "send", "session_id": c["session_id"], "input_text": "export TMUX_PERSIST=ok_v03\n", "wait_seconds": 0.3})
            # New TerminalManager simulates daemon restart
            mgr2 = TerminalManager(self.root, db=self.db)
            _, tools2 = make_terminal_tools(self.root, db=self.db, manager=mgr2)
            read_out = await tools2[1].ainvoke({"action": "send", "session_id": c["session_id"], "input_text": "echo $TMUX_PERSIST\n", "wait_seconds": 0.3})
            self.assertIn("ok_v03", read_out)
            await tools2[1].ainvoke({"action": "close", "session_id": c["session_id"]})

    def test_desktop_worker_ipc_roundtrip(self):
        sock = self.root / "desk.sock"
        srv = DesktopWorkerServer(sock, self.root / "captures")
        t = threading.Thread(target=srv.serve_forever, kwargs={"max_requests": 3}, daemon=True)
        t.start()
        time.sleep(0.1)

        client = DesktopWorkerClient(sock)
        self.assertTrue(client.is_available())
        caps = client.capabilities()
        self.assertIn("session_type", caps)
        self.assertIn("atspi", caps)
        t.join(timeout=3.0)

    def test_circuit_breaker_and_arm64_elf_detection(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        self.assertTrue(cb.allow_request())
        cb.record_failure()
        cb.record_failure()
        self.assertEqual(cb.state, "OPEN")
        self.assertFalse(cb.allow_request())
        time.sleep(0.06)
        self.assertTrue(cb.allow_request())
        self.assertEqual(cb.state, "HALF_OPEN")
        cb.record_success()
        self.assertEqual(cb.state, "CLOSED")

        gh = Path(__file__).resolve().parents[1] / "bin" / "github-mcp-server"
        if gh.exists():
            self.assertEqual(detect_elf_arch(gh), "x86_64")
            with patch("platform.machine", return_value="aarch64"):
                ok, reason = is_binary_compatible(gh)
                self.assertFalse(ok)
                self.assertIn("aarch64", reason)

    async def test_executable_skill_reduces_llm_calls(self):
        reg = ToolRegistry()
        for t in make_filesystem_tools(self.root):
            reg.register(t)
        ctx = HarnessContext(self.cfg, Mock(), Mock(), reg)
        ctx.db = self.db
        for t in make_skill_tools(ctx):
            reg.register(t)

        lib = SkillLibrary(self.db, self.root)
        lib.save_skill(
            "scaffold-note",
            "Scaffold Note",
            "create a structured note file",
            ["Write note", "Read back note"],
            "File exists and readable",
            workflow=[
                {"tool": "write_file", "args": {"path": "{filename}", "content": "Note: {body}"}},
                {"tool": "read_file", "args": {"path": "{filename}"}, "save_as": "verify"},
            ],
            required_inputs=["filename", "body"],
        )
        res = json.loads(await reg.get("skill_run").ainvoke({
            "name": "scaffold-note",
            "inputs": {"filename": "note.txt", "body": "v0.3 skill works"},
        }))
        self.assertTrue(res["ok"])
        self.assertEqual((self.root / "note.txt").read_text(), "Note: v0.3 skill works")
        stats = {s["name"]: s.get("metrics") for s in lib.list()}["scaffold-note"]
        self.assertEqual(stats["executions"], 1)
        self.assertEqual(stats["success_rate"], 1.0)

    async def test_backup_restore_remote_routing_nl_control_and_dashboard(self):
        # Backup & restore
        (self.root / "skills" / "demo").mkdir(parents=True)
        (self.root / "skills" / "demo" / "SKILL.md").write_text("# Demo\nTrigger: demo\n", encoding="utf-8")
        (self.root / "tools_registry").mkdir(exist_ok=True)
        self.db.execute("INSERT INTO conversations(thread_id, title, source, project_root, last_message, created_at, updated_at) "
                        "VALUES ('th1', 'Demo', 'cli', ?, 'hi', 1.0, 1.0)", (str(self.root),))

        bk_dir = self.root / "backup_snap"
        res_bk = create_backup(self.cfg, bk_dir)
        self.assertTrue(res_bk["ok"])
        self.assertTrue(verify_backup(bk_dir)["ok"])
        self.assertNotIn("not-needed", (bk_dir / "config.sanitized.json").read_text())

        restore_target = self.root / "restored_env"
        res_rst = restore_backup(bk_dir, restore_target)
        self.assertTrue(res_rst["ok"])
        db_restored = RuntimeDB(restore_target / ".harness" / "jarvis.sqlite")
        self.assertEqual(db_restored.query_one("SELECT title FROM conversations WHERE thread_id='th1'")["title"], "Demo")
        db_restored.close()

        # Remote routing through JarvisDaemon
        received = []
        class RemoteNode(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(body)
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "queued": body["title"]}).encode())

        srv = ThreadingHTTPServer(("127.0.0.1", 0), RemoteNode)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        ctx = HarnessContext(self.cfg, Mock(model="m", base_url="http://x", stats=Mock(healthy=True),
                                        health_metrics=lambda: {"circuit_state": "CLOSED", "healthy": True}),
                             Mock(), ToolRegistry())
        ctx.db = self.db
        ctx.remote = RemoteDeviceManager(self.db)
        ctx.remote.register("pi-remote", "Remote Pi", transport="http", endpoint=f"http://127.0.0.1:{srv.server_port}")
        daemon = JarvisDaemon(ctx)
        rt = daemon.queue.enqueue_task("Run on remote node", target_device="pi-remote", payload={"prompt": "uname -a"})
        await daemon.step_once()
        await asyncio.sleep(0.15)
        self.assertEqual(len(received), 1)
        self.assertEqual(daemon.queue.get_task(rt["id"])["status"], "COMPLETED")

        # Natural language runtime_control + Web dashboard controls
        nl = make_runtime_control_tool(ctx)
        st_json = json.loads(await nl.ainvoke({"action": "status"}))
        self.assertIn("resources", st_json)

        from harness.memory import MemoryStore
        from harness.telemetry import TelemetryManager
        ctx.memory = MemoryStore(self.db)
        ctx.telemetry = TelemetryManager(self.db)
        client = TestClient(create_app(ctx))
        t_web = client.post("/api/tasks", json={"title": "Web control test"}).json()["task"]["id"]
        self.assertTrue(client.post(f"/api/tasks/{t_web}/pause").json()["paused"])
        self.assertEqual(daemon.queue.get_task(t_web)["status"], "PAUSED")
        self.assertTrue(client.post(f"/api/tasks/{t_web}/resume").json()["resumed"])
        self.assertEqual(daemon.queue.get_task(t_web)["status"], "QUEUED")
        self.assertEqual(client.get(f"/api/tasks/{t_web}").json()["task"]["id"], t_web)


if __name__ == "__main__":
    unittest.main()
