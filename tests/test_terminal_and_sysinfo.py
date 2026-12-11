"""Tests for async Linux terminal engine, PTY sessions, process-tree cleanup, background jobs, and sysinfo."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

from harness.db import RuntimeDB
from harness.tools.sysinfo import detect_display_environment, inspect_system
from harness.tools.terminal import TerminalManager, _pid_alive, make_terminal_tools


class TerminalAndSysinfoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = RuntimeDB(self.root / "jarvis.sqlite")
        self.addCleanup(self.db.close)
        self.mgr, self.tools = make_terminal_tools(self.root, default_timeout=30, max_output=8000, db=self.db)
        self.by_name = {t.name: t for t in self.tools}

    async def asyncTearDown(self):
        await self.mgr.close()

    async def test_basic_concurrent_commands_and_cwd(self):
        (self.root / "sub").mkdir()
        res1, res2 = await asyncio.gather(
            self.by_name["terminal"].ainvoke({"command": "echo hello_jarvis"}),
            self.by_name["terminal"].ainvoke({"command": "pwd", "cwd": "sub"}),
        )
        self.assertIn("hello_jarvis", res1)
        self.assertIn("exit code: 0", res1)
        self.assertIn("sub", res2)

    async def test_timeout_kills_process_tree(self):
        pid_file = self.root / "child.pid"
        cmd = f'{sys.executable} -c \'import subprocess, time, pathlib; p = subprocess.Popen(["sleep", "30"]); pathlib.Path({json.dumps(str(pid_file))}).write_text(str(p.pid)); time.sleep(30)\''
        res = await self.by_name["terminal"].ainvoke({"command": cmd, "timeout": 1})
        self.assertIn("TIMEOUT", res)
        await asyncio.sleep(0.3)
        if pid_file.exists():
            child_pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_alive(child_pid))

    async def test_persistent_pty_session_keeps_env_and_cwd(self):
        created = json.loads(await self.by_name["terminal_session"].ainvoke({"action": "create"}))
        sid = created["session_id"]
        await self.by_name["terminal_session"].ainvoke({"action": "send", "session_id": sid, "input_text": "export JARVIS_VAR=pi4_ok\n", "wait_seconds": 0.2})
        out = await self.by_name["terminal_session"].ainvoke({"action": "send", "session_id": sid, "input_text": "echo $JARVIS_VAR\n", "wait_seconds": 0.3})
        self.assertIn("pi4_ok", out)
        closed = await self.by_name["terminal_session"].ainvoke({"action": "close", "session_id": sid})
        self.assertIn("Closed", closed)

    async def test_background_job_tail_reconcile_and_kill(self):
        started = json.loads(await self.by_name["terminal"].ainvoke({
            "command": "echo bg_start; sleep 20",
            "background": True,
        }))
        jid = started["job_id"]
        await asyncio.sleep(0.3)
        tail = await self.by_name["terminal_jobs"].ainvoke({"action": "tail", "job_id": jid})
        self.assertIn("bg_start", tail)

        insp = json.loads(await self.by_name["terminal_jobs"].ainvoke({"action": "inspect", "job_id": jid}))
        self.assertFalse(insp["pty_reattach_supported"])

        # Reconcile from a fresh TerminalManager instance (simulating daemon restart)
        mgr2 = TerminalManager(self.root, db=self.db)
        jobs = mgr2.list_jobs()
        self.assertTrue(any(j["id"] == jid and j["status"] == "running" for j in jobs))

        killed = json.loads(await self.by_name["terminal_jobs"].ainvoke({"action": "kill", "job_id": jid}))
        self.assertTrue(killed["ok"])
        await asyncio.sleep(0.2)
        self.assertFalse(_pid_alive(started["pid"]))

    def test_system_inspect_and_display_detection(self):
        info = inspect_system("all")
        self.assertIn("os", info)
        self.assertIn("memory", info)
        self.assertIn("disk", info)
        self.assertIn("desktop", info)
        self.assertGreater(info["memory"]["total_mib"], 0)
        disp = detect_display_environment()
        self.assertIn(disp["session_type"], {"x11", "wayland", "wayland+xwayland", "headless"})


if __name__ == "__main__":
    unittest.main()
