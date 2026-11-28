import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from harness.config import Config
from harness.graph import build_graph
from harness.tools.filesystem import make_filesystem_tools
from harness.tools.registry import ToolRegistry


def call(name, args, ident):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class GraphWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_run_keeps_valid_views_and_a_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for i in range(30):
            (root / f"f{i}.txt").write_text("\n".join(f"{i}-{n} " + "x" * 60 for n in range(60)))
        config = Config(max_steps=100, show_reasoning=False, context_budget_chars=12000,
                        max_tool_output_chars=3000, CHECKPOINT_DB=root / ".harness" / "c.sqlite")
        registry = ToolRegistry()
        for tool in make_filesystem_tools(root, 3000):
            registry.register(tool)
        sent = []

        async def fake_stream(messages, tools=None, **kw):
            sent.append(messages)
            n = len(sent)
            if n > 30:
                return {"content": "finished", "tool_calls": []}
            return {"content": f"reading file {n - 1}", "tool_calls": [call("read_file", {"path": f"f{n - 1}.txt"}, f"c{n}")]}

        ctx = SimpleNamespace(config=config, registry=registry, display=Mock(),
                              llm=SimpleNamespace(stream_chat=fake_stream))
        state = await build_graph(ctx).ainvoke(
            {"messages": [{"role": "system", "content": "SYSTEM PROMPT"}, {"role": "user", "content": "read everything"}]},
            {"recursion_limit": 300})
        self.assertTrue(state["done"])
        self.assertGreater(state["window_start"], 0)
        self.assertEqual(len(state["messages"]), 2 + 30 * 2 + 1)          # history itself is never trimmed
        for view in sent:
            self.assertEqual([m["role"] for m in view].count("system"), 1)
            self.assertEqual(view[1]["content"], "read everything")
            offered = set()
            for m in view:
                offered.update(t["id"] for t in m.get("tool_calls", []) or [])
                if m["role"] == "tool":
                    self.assertIn(m["tool_call_id"], offered)             # no orphan tool results
            self.assertLessEqual(sum(len(json.dumps(m)) for m in view), 12000 + 4000)
        last_view = sent[-1]
        last_system = last_view[0]["content"]
        self.assertTrue(last_system.startswith("SYSTEM PROMPT"))
        self.assertIn("Ledger", last_system)
        visible = {m["tool_call_id"] for m in last_view if m["role"] == "tool"}
        cut = [f"f{int(cid[1:]) - 1}.txt" for cid in (f"c{n}" for n in range(1, 31)) if cid not in visible]
        self.assertTrue(cut)                                              # something was removed from view
        self.assertIn(cut[-1], last_system)                               # the newest removed read is listed
        self.assertTrue(all(name in last_system for name in cut) or "older entries not listed" in last_system)


if __name__ == "__main__":
    unittest.main()
