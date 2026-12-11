"""Tests for 24/7 daemon, durable tasks, scheduler, event bus, resources, web dashboard, voice, and remote nodes."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from starlette.testclient import TestClient

from harness.config import Config
from harness.daemon import JarvisDaemon, TaskQueue
from harness.db import RuntimeDB
from harness.events import EventBus, NotificationManager
from harness.llm import LLMClient
from harness.memory import MemoryStore
from harness.remote import RemoteDeviceManager
from harness.resources import ResourceManager
from harness.scheduler import Scheduler, next_cron_timestamp
from harness.telemetry import TelemetryManager
from harness.tools.registry import ToolRegistry
from harness.voice import EnergyVAD, STTProvider, TTSProvider, VoicePipeline, WakeWordDetector
from harness.web import create_app


class DaemonSchedulerWebVoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = RuntimeDB(self.root / "jarvis.sqlite")
        self.addCleanup(self.db.close)
        self.cfg = Config(
            PROJECT_ROOT=self.root,
            EXTENSION_ROOT=self.root,
            CHECKPOINT_DB=self.root / "cp.sqlite",
            RUNTIME_DB=self.root / "jarvis.sqlite",
            LOG_FILE=self.root / "jarvis.log",
            DAEMON_DIR=self.root / "daemon",
            deployment_profile="pi4",
            max_concurrent_tasks=2,
            artifact_quota_mb=1,
            timezone="UTC",
        )
        self.reg = ToolRegistry()
        self.mem = MemoryStore(self.db)
        self.telem = TelemetryManager(self.db, self.root / "traces")
        self.llm = LLMClient("http://127.0.0.1:9/v1", "test-model", telemetry=self.telem)
        self.ctx = SimpleNamespace(
            config=self.cfg, db=self.db, registry=self.reg, display=Mock(),
            memory=self.mem, telemetry=self.telem, llm=self.llm,
            loaded_plugins=[], mcp_loaded=[], resources=ResourceManager(self.cfg, self.db),
            events=EventBus(self.db),
        )

    async def asyncTearDown(self):
        await self.llm.aclose()

    def test_durable_task_dependencies_leases_and_reconciliation(self):
        q = TaskQueue(self.db, lease_seconds=5.0)
        t1 = q.enqueue_task("Step 1", dedupe_key="dup-1")
        t1_dup = q.enqueue_task("Step 1 again", dedupe_key="dup-1")
        self.assertEqual(t1["id"], t1_dup["id"])

        t2 = q.enqueue_task("Step 2", depends_on=[t1["id"]])
        claimed = q.claim_next("worker-a")
        self.assertEqual(claimed["id"], t1["id"])
        # t2 blocked until t1 completes
        self.assertIsNone(q.claim_next("worker-a"))

        # Simulate expired lease crash recovery
        self.db.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?", (time.time() - 10, t1["id"]))
        recovered = q.recover_expired_leases()
        self.assertEqual(recovered, [t1["id"]])

        # Incomplete execution record reconciliation
        self.db.execute(
            "INSERT INTO execution_records(execution_id, task_id, tool_name, args_hash, status, started_at) "
            "VALUES ('exec-1', ?, 'terminal', 'abc', 'started', ?)",
            (t1["id"], time.time() - 5),
        )
        reconciled = q.reconcile_incomplete_executions()
        self.assertEqual(len(reconciled), 1)
        row = self.db.query_one("SELECT status, reconciled FROM execution_records WHERE execution_id='exec-1'")
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["reconciled"], 1)

        # Dependency failure propagation
        q.transition(t1["id"], "FAILED", error="boom")
        q.propagate_dependency_failures()
        self.assertEqual(q.get_task(t2["id"])["status"], "FAILED")

    def test_scheduler_cron_missed_policies_and_persistence(self):
        nxt = next_cron_timestamp("30 8 * * 1-5", 1700000000.0, "UTC")
        self.assertGreater(nxt, 1700000000.0)

        sched = Scheduler(self.db, default_timezone="UTC")
        s_once = sched.add("one_shot", "once", str(time.time() - 1), "Run once", next_run_at=time.time() - 1)
        s_skip = sched.add("skip_job", "interval", "60", "Skip overdue", missed_policy="skip", next_run_at=time.time() - 180)
        s_catch = sched.add("catch_job", "interval", "60", "Catch up", missed_policy="catch_up", next_run_at=time.time() - 150)

        due = sched.collect_due()
        names = [d["name"] for d in due]
        self.assertIn("one_shot", names)
        self.assertNotIn("skip_job", names)
        self.assertEqual(names.count("catch_job"), 3)
        self.assertEqual(sched.get(s_once["id"])["enabled"], 0)

    async def test_daemon_tick_executes_scheduled_and_watched_events(self):
        watch_dir = self.root / "watched"
        watch_dir.mkdir()
        ran = []

        async def executor(task):
            ran.append(task["title"])
            return {"ok": True, "result": f"done:{task['title']}"}

        daemon = JarvisDaemon(self.ctx, task_executor=executor)
        daemon.scheduler.add("morning", "interval", "60", "Prepare briefing", next_run_at=time.time() - 1)
        daemon.events.add_directory_watch(watch_dir, interval=0.0)
        daemon.events.subscribe("file.changed", lambda evt: asyncio.sleep(0))

        (watch_dir / "trigger.txt").write_text("hello", encoding="utf-8")
        res = await daemon.step_once()
        self.assertEqual(res["scheduled"], 1)
        self.assertEqual(res["events"], 1)
        self.assertEqual(res["claimed"], 1)
        await asyncio.sleep(0.15)
        self.assertTrue(any("morning" in r for r in ran))
        self.assertTrue(daemon.notifications.list(unread_only=True))

    def test_resource_manager_and_artifact_quota(self):
        rm = ResourceManager(self.cfg, self.db)
        snap = rm.snapshot()
        self.assertIn("mem_available_mb", snap)
        self.assertGreaterEqual(rm.recommended_concurrency(snap), 1)
        self.assertEqual(rm.recommended_concurrency({"mem_available_mb": 200, "mem_used_pct": 92.0, "temp_c": 50.0, "cpu_pct": 10.0}), 1)

        out_dir = self.root / "outputs"
        out_dir.mkdir()
        for i in range(5):
            p = out_dir / f"big_{i}.txt"
            p.write_bytes(b"x" * 350_000)
            time.sleep(0.01)
        res = rm.prune_artifacts()
        self.assertGreater(res["removed_files"], 0)

    def test_web_dashboard_api_and_webhook(self):
        app = create_app(self.ctx)
        client = TestClient(app)

        self.assertEqual(client.get("/").status_code, 200)
        st = client.get("/api/status").json()
        self.assertEqual(st["status"], "ok")

        created = client.post("/api/tasks", json={"title": "Check disk", "prompt": "df -h"}).json()
        tid = created["task"]["id"]
        self.assertEqual(client.get("/api/tasks").json()["tasks"][0]["id"], tid)
        self.assertTrue(client.post(f"/api/tasks/{tid}/cancel").json()["cancelled"])

        m = client.post("/api/memory", json={"content": "Server IP is 10.0.0.5", "category": "semantic"}).json()
        self.assertTrue(client.get("/api/memory?q=10.0.0.5").json()["memories"])
        self.assertEqual(client.delete(f"/api/memory/{m['id']}").json()["forgotten"], 1)

        wh = client.post("/api/webhook/deploy", json={"status": "green"}).json()
        self.assertTrue(wh["accepted"])

    async def test_voice_pipeline_vad_wakeword_stt_tts(self):
        vad = EnergyVAD(threshold_rms=200.0, silence_frames=2)
        loud = b"\x00\x10" * 160
        quiet = b"\x00\x00" * 160
        self.assertEqual(vad.process_frame(loud), "speech")
        self.assertEqual(vad.process_frame(quiet), "silence")
        self.assertEqual(vad.process_frame(quiet), "end_of_speech")

        wake = WakeWordDetector("jarvis")
        self.assertEqual(wake.matches_transcript("Jarvis check my schedule"), (True, "check my schedule"))
        self.assertEqual(wake.matches_transcript("random noise"), (False, ""))

        wav_path = self.root / "cmd.wav"
        VoicePipeline.write_pcm16_wav(loud * 5, wav_path)

        class FakeSTT(STTProvider):
            async def transcribe_wav(self, p):
                return "Jarvis what is status"

        spoken = []
        class FakeTTS(TTSProvider):
            async def speak(self, text):
                spoken.append(text)
                return {"spoken": True}

        async def handler(cmd):
            return f"Handled: {cmd}"

        pipe = VoicePipeline(handler, stt=FakeSTT(), tts=FakeTTS(), push_to_talk=False)
        res = await pipe.handle_audio_wav(wav_path)
        self.assertTrue(res["handled"])
        self.assertEqual(res["command"], "what is status")
        self.assertEqual(spoken, ["Handled: what is status"])

    async def test_remote_device_manager_http(self):
        class RemoteNode(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok"}).encode())
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"queued": body["title"]}).encode())

        srv = ThreadingHTTPServer(("127.0.0.1", 0), RemoteNode)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        mgr = RemoteDeviceManager(self.db)
        mgr.register("win-laptop", "Windows Laptop", platform="win32", transport="http",
                     endpoint=f"http://127.0.0.1:{srv.server_port}", capabilities=["desktop_win32"])
        health = await mgr.check_health("win-laptop")
        self.assertTrue(health["ok"])
        exec_res = await mgr.execute_task("win-laptop", "Open Notepad")
        self.assertTrue(exec_res["ok"])
        self.assertEqual(exec_res["response"]["queued"], "Open Notepad")


if __name__ == "__main__":
    unittest.main()
