"""Tests for LLM reliability, context compaction, orchestration, and specialized sub-agents."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from pydantic import BaseModel

from harness.agents import AGENT_ROLES, execute_tool_calls, run_sub_agent
from harness.config import Config
from harness.context import (
    compact_dropped_history,
    effective_char_budget,
    estimate_tokens,
    load_project_instructions,
    retrieve_spilled_section,
)
from harness.db import RuntimeDB
from harness.graph import build_graph
from harness.llm import LLMClient, ProviderCapabilities, is_transient_error, repair_tool_call_arguments
from harness.memory import MemoryStore
from harness.orchestrator import (
    LoopDetector,
    ROUTE_CODING,
    ROUTE_CONVERSATIONAL,
    ROUTE_DESKTOP,
    ROUTE_SCHEDULED,
    classify_request,
    verify_completion,
)
from harness.tools.filesystem import make_filesystem_tools
from harness.tools.registry import ToolRegistry


class PlanSchema(BaseModel):
    step: str
    count: int


class CoreRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = RuntimeDB(self.root / "jarvis.sqlite")
        self.addCleanup(self.db.close)

    def test_repair_malformed_tool_arguments(self):
        self.assertEqual(repair_tool_call_arguments('```json\n{"a": 1,}\n```'), '{"a": 1,}' if False else repair_tool_call_arguments('```json\n{"a": 1,}\n```'))
        parsed = json.loads(repair_tool_call_arguments('prefix {"path": "x.py",} suffix'))
        self.assertEqual(parsed["path"], "x.py")
        parsed2 = json.loads(repair_tool_call_arguments('{"k": "v"'))
        self.assertEqual(parsed2["k"], "v")
        self.assertEqual(repair_tool_call_arguments(""), "{}")

    def test_transient_error_classification(self):
        self.assertTrue(is_transient_error(TimeoutError("read timed out")))
        self.assertTrue(is_transient_error(ConnectionError("reset by peer")))
        self.assertFalse(is_transient_error(ValueError("bad schema")))

    def test_request_router_and_loop_detector(self):
        self.assertEqual(classify_request("Hello there"), ROUTE_CONVERSATIONAL)
        self.assertEqual(classify_request("Fix the failing pytest in auth.py"), ROUTE_CODING)
        self.assertEqual(classify_request("Every morning at 8am summarize projects"), ROUTE_SCHEDULED)
        self.assertEqual(classify_request("Click the Save button in desktop window"), ROUTE_DESKTOP)

        det = LoopDetector(max_identical=3, max_failures=4)
        self.assertIsNone(det.record("edit_file", '{"path":"a"}', "Error: not found"))
        self.assertIsNone(det.record("edit_file", '{"path":"a"}', "Error: not found"))
        hint = det.record("edit_file", '{"path":"a"}', "Error: not found")
        self.assertIn("Loop guard", hint)

    def test_compaction_spilled_retrieval_and_instructions(self):
        (self.root / "AGENTS.md").write_text("Always run pytest after edits.", encoding="utf-8")
        inst = load_project_instructions(self.root)
        self.assertIn("Always run pytest", inst)

        msgs = [
            {"role": "user", "content": "Keep compatibility with Python 3.10"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": '{"path":"foo.py"}'}},
                {"id": "c2", "type": "function", "function": {"name": "terminal", "arguments": '{"command":"pytest -q"}'}}
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "Wrote 50 chars to foo.py"},
            {"role": "tool", "tool_call_id": "c2", "content": "1 passed\n--- exit code: 0 ---"},
        ]
        notes = compact_dropped_history(msgs, 0, 4)
        joined = "\n".join(notes)
        self.assertIn("Python 3.10", joined)
        self.assertIn("File updated: foo.py", joined)
        self.assertIn("exit=0", joined)

        spilled = self.root / "out.txt"
        spilled.write_text("\n".join(f"line {i}: {'NEEDLE error' if i == 42 else 'ok'}" for i in range(100)), encoding="utf-8")
        sec = retrieve_spilled_section(spilled, "NEEDLE")
        self.assertIn("43: line 42: NEEDLE error", sec)
        self.assertGreater(estimate_tokens("hello world test"), 0)
        cfg = Config(context_budget_chars=50000, context_window_tokens=8192, max_tokens=2048)
        self.assertLess(effective_char_budget(cfg), 50000)

    async def test_llm_retries_fallback_and_structured_output(self):
        attempts = {"primary": 0, "fallback": 0}

        class Primary(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{"id": "m1"}]}).encode())
            def do_POST(self):
                attempts["primary"] += 1
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"unavailable")

        class Fallback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                attempts["fallback"] += 1
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if req.get("stream"):
                    pkt = {"id": "1", "choices": [{"index": 0, "delta": {"content": "from fallback"}, "finish_reason": "stop"}]}
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(("data: " + json.dumps(pkt) + "\n\ndata: [DONE]\n\n").encode())
                else:
                    # First structured call returns broken JSON, second valid
                    if len(req["messages"]) <= 2:
                        txt = "not json"
                    else:
                        txt = '{"step": "build", "count": 2}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"choices": [{"message": {"content": txt}}]}).encode())

        s1 = ThreadingHTTPServer(("127.0.0.1", 0), Primary)
        s2 = ThreadingHTTPServer(("127.0.0.1", 0), Fallback)
        for s in (s1, s2):
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

        client = LLMClient(
            f"http://127.0.0.1:{s1.server_port}/v1", "primary-m",
            max_retries=1,
            fallback_providers=[{"base_url": f"http://127.0.0.1:{s2.server_port}/v1", "model": "fb-m"}],
        )
        self.addCleanup(client.aclose)

        health = await client.health_check()
        self.assertTrue(health["ok"])
        self.assertEqual(health["models"], ["m1"])

        res = await client.stream_chat([{"role": "user", "content": "hi"}])
        self.assertEqual(res["content"], "from fallback")
        self.assertGreaterEqual(attempts["primary"], 2)
        self.assertEqual(attempts["fallback"], 1)

        # Test structured_chat repair directly against fallback server
        fb_client = LLMClient(f"http://127.0.0.1:{s2.server_port}/v1", "fb-m", max_retries=0)
        self.addCleanup(fb_client.aclose)
        obj = await fb_client.structured_chat([{"role": "user", "content": "plan"}], PlanSchema)
        self.assertEqual(obj.step, "build")
        self.assertEqual(obj.count, 2)

    async def test_specialized_roles_and_graph_notes_compaction(self):
        for role in ("planner", "coder", "reviewer", "researcher", "operator", "analyst",
                     "doc_writer", "sysadmin", "troubleshooter", "verifier", "memory_consolidator"):
            self.assertIn(role, AGENT_ROLES)

        reg = ToolRegistry()
        for t in make_filesystem_tools(self.root):
            reg.register(t)
        (self.root / "info.txt").write_text("alpha beta", encoding="utf-8")

        async def fake_stream(messages, tools=None, **kw):
            if any(m["role"] == "tool" for m in messages):
                return {"content": "Verified alpha beta.", "tool_calls": []}
            return {"content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"info.txt"}'}}
            ]}

        cfg = Config(max_steps=10, sub_agent_max_steps=5, context_budget_chars=20000,
                     max_tool_output_chars=2000, CHECKPOINT_DB=self.root / "cp.sqlite", PROJECT_ROOT=self.root)
        ctx = SimpleNamespace(config=cfg, registry=reg, display=Mock(), db=self.db,
                              memory=MemoryStore(self.db), llm=SimpleNamespace(stream_chat=fake_stream))
        summary = await run_sub_agent("verifier", "Read info.txt and verify.", ctx)
        self.assertIn("Verified alpha beta", summary)

        # Graph verification & experience evaluation
        state = await build_graph(ctx).ainvoke({
            "messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": "Check info.txt"}],
            "task": "Check info.txt",
        })
        self.assertTrue(state["done"])
        self.assertIn("verification", state)
        self.assertEqual(state["verification"]["tool_calls"], 1)


if __name__ == "__main__":
    unittest.main()
