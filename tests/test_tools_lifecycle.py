"""Tests for unified tool registry, meta-tool lifecycle/rollback, skills metrics, MCP reconnect, and self-improve."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from langchain_core.tools import StructuredTool

from harness.config import Config
from harness.db import RuntimeDB
from harness.mcp_client import MCPManager
from harness.plugins import load_plugins, reload_plugins
from harness.self_improve import SelfImprover
from harness.skills import SkillLibrary, make_skill_tools
from harness.tools.meta_tool import make_manage_tool_lifecycle, make_meta_tool
from harness.tools.registry import ToolMetadata, ToolRegistry, make_discovery_tools


class ToolLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "tools_registry").mkdir()
        (self.root / "plugins").mkdir()
        self.db = RuntimeDB(self.root / "jarvis.sqlite")
        self.addCleanup(self.db.close)
        self.cfg = Config(
            PROJECT_ROOT=self.root,
            EXTENSION_ROOT=self.root,
            TOOLS_REGISTRY_DIR=self.root / "tools_registry",
            PLUGINS_DIR=self.root / "plugins",
            CHECKPOINT_DB=self.root / "cp.sqlite",
            RUNTIME_DB=self.root / "jarvis.sqlite",
        )
        self.reg = ToolRegistry()
        self.ctx = SimpleNamespace(config=self.cfg, registry=self.reg, db=self.db, display=Mock())

    def test_registry_metadata_discovery_and_activation(self):
        t1 = StructuredTool.from_function(func=lambda x: x, name="read_file", description="Read files")
        t2 = StructuredTool.from_function(func=lambda x: x, name="custom_csv_pivot", description="Pivot CSV tables")
        self.reg.register(t1)
        self.reg.register(t2, metadata=ToolMetadata(name="custom_csv_pivot", description="Pivot CSV tables", category="data"))
        for dt in make_discovery_tools(self.reg):
            self.reg.register(dt)

        active_before = [s["function"]["name"] for s in self.reg.active_openai_tools()]
        self.assertIn("read_file", active_before)
        self.assertNotIn("custom_csv_pivot", active_before)

        found = self.reg.get("discover_tools").invoke({"query": "pivot csv"})
        self.assertIn("custom_csv_pivot", found)
        self.reg.get("activate_tools").invoke({"names": ["custom_csv_pivot"]})
        active_after = [s["function"]["name"] for s in self.reg.active_openai_tools()]
        self.assertIn("custom_csv_pivot", active_after)

    async def test_meta_tool_tests_versioning_and_rollback(self):
        create_tool = make_meta_tool(self.ctx)
        manage_tool = make_manage_tool_lifecycle(self.ctx)

        # Failing test blocks registration
        bad = await create_tool.ainvoke({
            "name": "adder_tool",
            "description": "Adds two numbers together accurately.",
            "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]},
            "code": "return str(a - b)",
            "test_code": "def test_add():\n    assert run(2, 3) == '5'\n",
        })
        self.assertIn("failed verification tests", bad)
        self.assertIsNone(self.reg.get("adder_tool"))

        # Missing dependency check
        dep_fail = await create_tool.ainvoke({
            "name": "need_fake_pkg",
            "description": "Requires nonexistent package.",
            "parameters": {"type": "object", "properties": {}},
            "code": "return 'ok'",
            "dependencies": ["nonexistent_xyz_pkg_12345"],
        })
        self.assertIn("missing Python dependencies", dep_fail)

        # v1 passes and registers
        v1 = await create_tool.ainvoke({
            "name": "adder_tool",
            "description": "Adds two numbers together accurately.",
            "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]},
            "code": "return str(a + b)",
            "test_code": "def test_add():\n    assert run(2, 3) == '5'\n",
        })
        self.assertIn("v1 tested, created, and registered", v1)
        self.assertEqual(self.reg.get("adder_tool").invoke({"a": 4, "b": 5}), "9")

        # Update to v2
        v2 = await create_tool.ainvoke({
            "name": "adder_tool",
            "description": "Adds two numbers together accurately (v2).",
            "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]},
            "code": "return f'sum={a + b}'",
            "test_code": "def test_add():\n    assert run(2, 3) == 'sum=5'\n",
        })
        self.assertIn("v2 tested, created, and registered", v2)
        self.assertEqual(self.reg.get("adder_tool").invoke({"a": 4, "b": 5}), "sum=9")

        # Rollback to v1
        rb = await manage_tool.ainvoke({"action": "rollback", "name": "adder_tool", "version": 1})
        self.assertIn("Rolled back", rb)
        self.assertEqual(self.reg.get("adder_tool").invoke({"a": 4, "b": 5}), "9")

    def test_skill_library_metrics_and_candidate_updates(self):
        lib = SkillLibrary(self.db, self.root)
        p = lib.save_skill("backup-check", "Backup Check", "verify backups", ["Check dir", "Verify hash"], "Exit 0")
        self.assertTrue(p.exists())
        cand = lib.save_skill("backup-check", "Backup Check v2", "verify backups", ["Step A"], "Exit 0", candidate=True)
        self.assertEqual(cand.name, "SKILL.candidate.md")
        self.assertIn("Check dir", lib.read("backup-check"))  # active skill untouched

        for t in make_skill_tools(self.ctx):
            self.reg.register(t)
        self.reg.get("skill_record_outcome").invoke({"skill_name": "backup-check", "success": True, "duration_seconds": 1.5})
        self.reg.get("skill_record_outcome").invoke({"skill_name": "backup-check", "success": False, "duration_seconds": 2.5, "notes": "disk full"})
        items = {s["name"]: s for s in lib.list()}
        self.assertEqual(items["backup-check"]["metrics"]["executions"], 2)
        self.assertEqual(items["backup-check"]["metrics"]["success_rate"], 0.5)

    def test_plugin_reload(self):
        pfile = self.root / "plugins" / "hello_plugin.py"
        pfile.write_text(
            "from langchain_core.tools import StructuredTool\n"
            "def register(reg, ctx):\n"
            "    reg.register(StructuredTool.from_function(func=lambda: 'v1', name='hello_plug', description='hello'))\n",
            encoding="utf-8",
        )
        self.ctx.loaded_plugins = load_plugins(self.ctx)
        self.assertEqual(self.reg.get("hello_plug").invoke({}), "v1")

        pfile.write_text(
            "from langchain_core.tools import StructuredTool\n"
            "def register(reg, ctx):\n"
            "    reg.register(StructuredTool.from_function(func=lambda: 'v2', name='hello_plug', description='hello'))\n",
            encoding="utf-8",
        )
        reload_plugins(self.ctx)
        self.assertEqual(self.reg.get("hello_plug").invoke({}), "v2")

    async def test_mcp_real_stdio_connect_and_failure_isolation(self):
        echo_script = Path(__file__).resolve().parents[1] / "mcp_servers" / "echo_server.py"
        mcp_cfg = self.root / ".mcp.json"
        mcp_cfg.write_text(json.dumps({
            "mcpServers": {
                "echo": {"command": sys.executable, "args": [str(echo_script)], "timeout": 10},
                "broken": {"command": "/nonexistent/binary/xyz", "args": [], "timeout": 2},
            }
        }), encoding="utf-8")
        mgr = MCPManager(self.cfg, self.reg)
        self.addCleanup(mgr.close)
        loaded = await mgr.load(mcp_cfg)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(mgr.health["echo"]["status"], "healthy")
        self.assertEqual(mgr.health["broken"]["status"], "unhealthy")
        reconn = await mgr.reconnect("echo", retries=1)
        self.assertTrue(reconn["ok"])

    def test_self_improver_staging_and_rollback(self):
        # Create minimal mini-repo with tests
        repo = self.root / "mini_repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
        (repo / "tests" / "test_mod.py").write_text("from mod import val\ndef test_v(): assert val() == 1\n", encoding="utf-8")

        imp = SelfImprover(repo, self.root / "upgrades")
        bad = imp.propose_and_test("mod.py", "def val():\n    return 99\n", description="break it")
        self.assertFalse(bad["tests_passed"])
        self.assertFalse(imp.apply(bad["upgrade_id"])["ok"])

        good = imp.propose_and_test("mod.py", "def val():\n    return 1  # improved\n", description="safe comment")
        self.assertTrue(good["tests_passed"])
        self.assertTrue(imp.apply(good["upgrade_id"])["ok"])
        self.assertIn("improved", (repo / "mod.py").read_text())
        self.assertTrue(imp.rollback(good["upgrade_id"])["ok"])
        self.assertNotIn("improved", (repo / "mod.py").read_text())


if __name__ == "__main__":
    unittest.main()
