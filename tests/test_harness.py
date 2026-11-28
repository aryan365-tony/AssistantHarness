import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from harness.agents import execute_tool_calls
from harness.cli import configure_session
from harness.config import Config, load_config
from harness.context import manage_context
from harness.graph import build_graph
from harness.tools.filesystem import make_filesystem_tools
from harness.tools.registry import ToolRegistry


def call(name, args, ident):
    return {"id": ident, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = Config(max_steps=30, show_reasoning=False, context_budget_chars=1200,
                             max_tool_output_chars=200, CHECKPOINT_DB=self.root / "test.sqlite")
        self.registry = ToolRegistry()
        for tool in make_filesystem_tools(self.root):
            self.registry.register(tool)
        self.ctx = SimpleNamespace(config=self.config, registry=self.registry, display=Mock(),
                                   llm=SimpleNamespace(stream_chat=AsyncMock()))
        self.messages = [{"role": "system", "content": "instructions"},
                         {"role": "user", "content": "fix the code"}]

    async def test_long_graph_pause_resume(self):
        cfg = configure_session(self.config, "long")
        first = call("write_file", {"path": "a", "content": "done"}, "1")
        calls = [first] + [call("read_file", {"path": "a"}, str(i)) for i in range(2, 31)]
        self.ctx.llm.stream_chat.side_effect = [
            {"content": "", "tool_calls": [tc]} for tc in calls
        ] + [{"content": "finished", "tool_calls": []}]
        async with AsyncSqliteSaver.from_conn_string(str(self.config.CHECKPOINT_DB)) as cp:
            graph = build_graph(self.ctx, cp)
            state = await graph.ainvoke({"messages": self.messages}, cfg)
            self.assertTrue(state["paused"])
            self.assertEqual(state["messages"][-1]["tool_call_id"], "30")
            self.assertEqual(len(state["messages"]), 62)
        async with AsyncSqliteSaver.from_conn_string(str(self.config.CHECKPOINT_DB)) as cp:
            graph = build_graph(self.ctx, cp)
            saved = (await graph.aget_state(cfg)).values
            result = await graph.ainvoke({**saved, "paused": False, "iteration": 0}, cfg)
            self.assertEqual(result["result"], "finished")
            self.assertTrue(result["done"])
        self.assertEqual((self.root / "a").read_text(), "done")

    async def test_interrupted_provider_resumes_pending_node(self):
        cfg = configure_session(self.config, "interrupt")
        self.ctx.llm.stream_chat.side_effect = [
            {"content": "", "tool_calls": [call("write_file", {"path": "a", "content": "first"}, "1")]},
            ConnectionError("provider offline"),
            {"content": "finished", "tool_calls": []},
        ]
        async with AsyncSqliteSaver.from_conn_string(str(self.config.CHECKPOINT_DB)) as cp:
            graph = build_graph(self.ctx, cp)
            with self.assertRaises(ConnectionError):
                await graph.ainvoke({"messages": self.messages}, cfg)
        (self.root / "a").write_text("external change")
        async with AsyncSqliteSaver.from_conn_string(str(self.config.CHECKPOINT_DB)) as cp:
            graph = build_graph(self.ctx, cp)
            self.assertEqual((await graph.aget_state(cfg)).next, ("agent",))
            result = await graph.ainvoke(None, cfg)
            self.assertTrue(result["done"])
        self.assertEqual((self.root / "a").read_text(), "external change")

    async def test_batch_barriers_and_dispatch(self):
        active, peak = 0, 0
        async def read(args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return "read"
        async def write(args):
            self.assertEqual(active, 0)
            return "written"
        registry = {"read_file": SimpleNamespace(ainvoke=read),
                    "write_file": SimpleNamespace(ainvoke=write)}
        names = ["read_file"] * 5 + ["write_file", "read_file"]
        calls = [call(n, {}, str(i)) for i, n in enumerate(names)]
        results = await execute_tool_calls(calls, registry, self.ctx, "orchestrator")
        self.assertEqual([r["tool_call_id"] for r in results], [c["id"] for c in calls])
        self.assertEqual(peak, 4)
        self.assertEqual(results[5]["content"], "written")
        denied = await execute_tool_calls([calls[5]], registry, self.ctx, "explorer")
        self.assertIn("cannot call", denied[0]["content"])
        calls[5]["function"]["arguments"] = "{"
        invalid = await execute_tool_calls([calls[5]], registry, self.ctx, "orchestrator")
        self.assertIn("Invalid tool arguments", invalid[0]["content"])

    async def test_repository_search(self):
        (self.root / ".harness").mkdir()
        (self.root / ".harness" / "trace").write_text("needle")
        (self.root / "app.py").write_text("first\nneedle\nlast\n")
        matches = await self.registry.get("grep_files").ainvoke({"pattern": "needle"})
        self.assertEqual(matches, "app.py:2: needle")
        result = await self.registry.get("read_file").ainvoke({"path": "app.py", "start_line": 2, "end_line": 2})
        self.assertEqual(result, "2: needle")

    def test_exchanges_stay_together(self):
        messages = self.messages.copy()
        for i in range(3):
            messages.extend([{"role": "assistant", "content": None,
                              "tool_calls": [call("read_file", {}, str(i))]},
                             {"role": "tool", "tool_call_id": str(i), "content": "x" * 300}])
        view = manage_context(messages, 480, 40)
        self.assertEqual(view[:2], self.messages)
        self.assertEqual([m["role"] for m in view[2:]], ["assistant", "tool"])
        self.assertEqual(len(messages[-1]["content"]), 300)

    def test_environment_and_workspace(self):
        with patch("pathlib.Path.cwd", return_value=self.root), patch.dict(
                os.environ, {"HARNESS_MAX_STEPS": "7", "HARNESS_SHOW_REASONING": "0"}):
            config = load_config()
        self.assertEqual(config.max_steps, 7)
        self.assertFalse(config.show_reasoning)
        self.assertEqual(config.PROJECT_ROOT, self.root)
        configure_session(config, "a")
        first = config.STATE_FILE
        configure_session(config, "b")
        self.assertNotEqual(first, config.STATE_FILE)
