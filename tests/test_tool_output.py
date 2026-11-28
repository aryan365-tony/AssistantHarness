import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from harness.agents import execute_tool_calls
from harness.config import Config
from harness.tools.filesystem import make_filesystem_tools
from harness.tools.registry import ToolRegistry


def call(name, args, ident):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class ToolOutputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = Config(max_tool_output_chars=1000, CHECKPOINT_DB=self.root / ".harness" / "c.sqlite")
        self.ctx = SimpleNamespace(config=self.config, display=Mock())

    async def read(self, **args):
        tools = {t.name: t for t in make_filesystem_tools(self.root, 1000)}
        return await tools["read_file"].ainvoke(args)

    async def test_small_read_unchanged(self):
        (self.root / "a.txt").write_text("first\nneedle\nlast\n")
        self.assertEqual(await self.read(path="a.txt", start_line=2, end_line=2), "2: needle")
        self.assertEqual(await self.read(path="a.txt"), "1: first\n2: needle\n3: last")

    async def test_big_read_stops_on_a_line_and_says_where_to_resume(self):
        (self.root / "big.txt").write_text("\n".join(f"line {i} " + "x" * 40 for i in range(1, 201)))
        out = await self.read(path="big.txt")
        self.assertLessEqual(len(out), 1000)
        body, footer = out.rsplit("\n", 1)
        last = int(body.rsplit("\n", 1)[1].split(":")[0])
        self.assertIn(f"start_line={last + 1}", footer)
        self.assertIn("of 200", footer)
        # following the footer reads the next line with nothing lost or repeated
        nxt = await self.read(path="big.txt", start_line=last + 1)
        self.assertTrue(nxt.startswith(f"{last + 1}: line {last + 1} "))

    async def test_single_huge_line_is_cut_and_flagged(self):
        (self.root / "one.txt").write_text("y" * 5000)
        out = await self.read(path="one.txt")
        self.assertLessEqual(len(out), 1000)
        self.assertIn("line truncated", out)

    async def run_tool(self, name, text):
        async def ainvoke(args):
            return text
        reg = {name: SimpleNamespace(ainvoke=ainvoke)}
        return (await execute_tool_calls([call(name, {}, "id1")], reg, self.ctx, "orchestrator"))[0]["content"]

    async def test_oversize_output_is_saved_and_pointed_to(self):
        text = "\n".join(f"row {i}" for i in range(2000))
        shown = await self.run_tool("grep_files", text)
        self.assertLessEqual(len(shown), 1000)
        saved = next((self.root / ".harness" / "outputs").glob("*.txt"))
        self.assertEqual(saved.read_text(), text)                  # nothing lost
        self.assertIn(str(saved), shown)
        self.assertTrue(shown.startswith("row 0\nrow 1\n"))

    async def test_reused_call_id_keeps_both_outputs(self):
        for char in ("a", "b"):
            await self.run_tool("terminal", char * 4000)
        files = (self.root / ".harness" / "outputs").glob("*.txt")
        self.assertEqual({p.read_text() for p in files}, {"a" * 4000, "b" * 4000})

    async def test_terminal_keeps_head_and_exit_code(self):
        text = "\n".join(f"log {i}" for i in range(2000)) + "\n--- exit code: 1 ---"
        shown = await self.run_tool("terminal", text)
        self.assertLessEqual(len(shown), 1000)
        self.assertTrue(shown.startswith("log 0"))
        self.assertTrue(shown.endswith("--- exit code: 1 ---"))
        self.assertIn("omitted", shown)

    async def test_small_output_and_read_file_pass_through(self):
        self.assertEqual(await self.run_tool("grep_files", "short"), "short")
        big = "z" * 5000
        self.assertEqual(await self.run_tool("read_file", big), big)   # read_file manages its own cap


if __name__ == "__main__":
    unittest.main()
