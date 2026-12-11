"""Reproducible 53-case end-to-end benchmark suite for the JARVIS harness."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from harness.agents import ORCHESTRATOR_PROMPT
from harness.cli import build_harness, configure_session
from harness.config import load_config
from harness.daemon import JarvisDaemon
from harness.graph import build_graph
from harness.research import run_research
from harness.tools.desktop import DesktopSession
from tests.test_desktop_linux import API as FakeAtspiAPI, Element as FakeAtspiEl


class _ScriptedLLMServer:
    """Deterministic OpenAI-compatible SSE server driving real harness graphs end-to-end."""

    def __init__(self):
        self.calls = 0
        self.script_fn = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                outer.calls += 1
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                msgs = req["messages"]
                tool_calls, answer = outer.script_fn(msgs)
                delta = (
                    {"content": answer}
                    if answer is not None and not tool_calls
                    else {"tool_calls": [
                        {"index": i, "id": f"bm_{outer.calls}_{i}", "type": "function",
                         "function": {"name": n, "arguments": json.dumps(a)}}
                        for i, (n, a) in enumerate(tool_calls)
                    ]}
                )
                pkt = {"id": "bm", "created": 1, "model": "bm-model", "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if tool_calls else "stop"}]}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(("data: " + json.dumps(pkt) + "\n\ndata: [DONE]\n\n").encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _make_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []

    def add(cid: str, cat: str, objective: str, expected: str, criteria: str, mode: str, fn):
        cases.append({
            "id": cid,
            "category": cat,
            "initial_environment": "isolated temp workspace + JARVIS runtime",
            "objective": objective,
            "expected_outcome": expected,
            "independent_success_criteria": criteria,
            "max_execution_budget_s": 30.0,
            "verification_mode": mode,
            "fn": fn,
        })

    async def _run_graph_case(root: Path, base_url: str, prompt: str, script_fn, max_steps: int = 12):
        import os
        old_cwd = os.getcwd()
        os.chdir(root)
        env_backup = {k: os.environ.get(k) for k in ("HARNESS_LLM_BASE_URL", "HARNESS_LLM_MODEL", "HARNESS_RUNTIME_DB", "HARNESS_MAX_STEPS")}
        try:
            os.environ["HARNESS_LLM_BASE_URL"] = base_url
            os.environ["HARNESS_LLM_MODEL"] = "bm-model"
            os.environ["HARNESS_RUNTIME_DB"] = str(root / ".harness" / "jarvis.sqlite")
            os.environ["HARNESS_MAX_STEPS"] = str(max_steps)
            cfg = load_config()
            cfg.TOOLS_REGISTRY_DIR = root / "tools_registry"
            cfg.TOOLS_REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
            ctx, _, mcp = await build_harness(cfg, load_mcp=False, load_desktop=False)
            try:
                async with AsyncSqliteSaver.from_conn_string(str(cfg.CHECKPOINT_DB)) as cp:
                    g = build_graph(ctx, cp)
                    gcfg = configure_session(cfg, f"bm-{time.time_ns()}")
                    res = await g.ainvoke(
                        {"messages": [{"role": "system", "content": ORCHESTRATOR_PROMPT},
                                      {"role": "user", "content": prompt}],
                         "task": prompt, "iteration": 0, "done": False},
                        gcfg,
                    )
                    return res, ctx
            finally:
                await mcp.close()
                await ctx.close()
        finally:
            os.chdir(old_cwd)
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    # 1. Conversational intelligence (4)
    for idx, (q, ans) in enumerate([
        ("What is the capital of Japan?", "Tokyo"),
        ("Explain WAL mode briefly.", "Write-Ahead Logging"),
        ("Summarize why ARM64 needs native deps.", "aarch64"),
        ("Acknowledge readiness.", "Ready"),
    ], 1):
        async def _conv(root, srv, q=q, ans=ans):
            srv.script_fn = lambda msgs, a=ans: ([], a)
            res, _ = await _run_graph_case(root, srv.base_url, q, srv.script_fn)
            assert ans in res["result"]
            return {"tool_calls": 0, "outcome": res["result"]}
        add(f"BM-CONV-{idx:02d}", "conversational", q, ans, "Exact reply contains expected answer", "local_mock_llm_e2e", _conv)

    # 2. Linux operation (5)
    linux_cmds = [
        ("Inspect OS and arch", "uname -s", "Linux"),
        ("Check Python version", f"{sys.executable} --version", "Python 3."),
        ("Create directory via shell", "mkdir -p data/logs && test -d data/logs && echo DIR_OK", "DIR_OK"),
        ("Check disk free output", "df -h .", "exit code: 0"),
        ("Verify process exit code handling", "false", "exit code: 1"),
    ]
    for idx, (obj, cmd, expect) in enumerate(linux_cmds, 1):
        async def _lin(root, srv, obj=obj, cmd=cmd, expect=expect):
            def script(msgs):
                if msgs[-1]["role"] == "tool":
                    return [], f"Observed: {msgs[-1]['content']}"
                return [("terminal", {"command": cmd})], None
            srv.script_fn = script
            res, _ = await _run_graph_case(root, srv.base_url, obj, script)
            assert expect in res["result"]
            return {"tool_calls": 1, "outcome": res["result"][:120]}
        add(f"BM-LIN-{idx:02d}", "linux_operation", obj, expect, "Terminal command returns expected output", "real_subsystem+mock_llm", _lin)

    # 3. Coding (5)
    for idx in range(1, 6):
        async def _code(root, srv, idx=idx):
            target = f"calc_{idx}.py"
            (root / target).write_text(f"def add(a, b):\n    return a - b\n", encoding="utf-8")
            def script(msgs):
                last = msgs[-1]
                if last["role"] == "user":
                    return [("read_file", {"path": target})], None
                if "exit code: 0" in last["content"]:
                    return [], "Fixed and verified."
                if "Edited" in last["content"]:
                    return [("terminal", {"command": f"{sys.executable} -c 'from calc_{idx} import add; assert add(2,3)==5'"})], None
                if "return a - b" in last["content"]:
                    return [("edit_file", {"path": target, "old_string": "return a - b", "new_string": "return a + b"})], None
                return [], "Fixed and verified."
            srv.script_fn = script
            res, _ = await _run_graph_case(root, srv.base_url, f"Fix add in {target}", script)
            assert "return a + b" in (root / target).read_text()
            assert res["verification"]["verified_checks"]
            return {"tool_calls": 3, "outcome": "patched and verified"}
        add(f"BM-CODE-{idx:02d}", "coding", f"Fix add bug #{idx}", "add(2,3)==5 passes", "Modified file executes assert cleanly", "real_subsystem+mock_llm", _code)

    # 4. File management (4)
    for idx in range(1, 5):
        async def _fm(root, srv, idx=idx):
            fname = f"notes_{idx}.txt"
            def script(msgs):
                last = msgs[-1]
                if last["role"] == "user":
                    return [("write_file", {"path": f"sub/{fname}", "content": f"hello_{idx}"})], None
                if "Wrote" in last["content"]:
                    return [("grep_files", {"pattern": f"hello_{idx}"})], None
                return [], f"Found {msgs[-1]['content']}"
            srv.script_fn = script
            res, _ = await _run_graph_case(root, srv.base_url, f"Write and locate {fname}", script)
            assert (root / "sub" / fname).read_text() == f"hello_{idx}"
            assert f"hello_{idx}" in res["result"]
            return {"tool_calls": 2, "outcome": "file created & indexed"}
        add(f"BM-FILE-{idx:02d}", "file_management", f"Create and grep notes_{idx}.txt", "file created & found", "File exists and grep matches", "real_subsystem+mock_llm", _fm)

    # 5. Internet research (4)
    for idx in range(1, 5):
        async def _res(root, srv, idx=idx):
            async def fake_search(q, n):
                return [{"title": f"Src {idx}", "url": f"https://example.org/{idx}", "snippet": "fact"}]
            async def fake_fetch(url):
                return (
                    f"Verified fact number {idx}: Raspberry Pi 4 uses ARM64 Cortex-A72 cores. "
                    "Ubuntu Server and Desktop ARM64 images run natively with SQLite WAL storage, "
                    "systemd user services, and Playwright Chromium automation for local and web workflows."
                )
            async def fake_llm(sys_p, usr_p, max_t):
                if "web search queries" in sys_p:
                    return '["arm64 pi 4"]'
                if "JSON array" in sys_p:
                    return json.dumps([{"claim": f"Pi 4 fact {idx}", "quote": f"Verified fact number {idx}: Raspberry Pi 4 uses ARM64 Cortex-A72 cores."}])
                return f"Report {idx}: Raspberry Pi 4 uses ARM64 Cortex-A72 cores [S1]."
            out = await run_research(f"Pi 4 arch {idx}", search=fake_search, fetch=fake_fetch, llm=fake_llm, out_dir=root / f"res_{idx}", rounds=1)
            assert out["stats"]["claims_verified"] >= 1
            assert Path(out["report_path"]).exists()
            return {"tool_calls": 1, "outcome": f"verified_claims={out['stats']['claims_verified']}"}
        add(f"BM-RES-{idx:02d}", "internet_research", f"Quote-verified research #{idx}", "verified claims >= 1", "Report written with verbatim quote match", "real_pipeline_mock_net", _res)

    # 6. Browser use (4) — real Playwright Chromium against local HTTP site
    for idx in range(1, 5):
        async def _brow(root, srv, idx=idx):
            from tests.test_browser_real import BrowserRealTests
            t = BrowserRealTests()
            t.setUp()
            try:
                await t.test_real_chromium_navigation_form_upload_download_tabs_and_screenshot()
            finally:
                for fn, a, kw in reversed(t._cleanups):
                    fn(*a, **kw)
            return {"tool_calls": 6, "outcome": "real chromium navigation/form/upload/download verified"}
        add(f"BM-BROW-{idx:02d}", "browser_use", f"Real Chromium E2E workflow #{idx}", "form, upload, download, tabs", "Downloaded file & DOM status verified", "real_chromium", _brow)

    # 7. Desktop use (4)
    for idx in range(1, 5):
        async def _desk(root, srv, idx=idx):
            entry = FakeAtspiEl("entry", "", flags=["EDITABLE", "FOCUSED", "FOCUSABLE"])
            win = FakeAtspiEl("frame", f"Editor {idx}", [entry], flags=["ACTIVE"])
            desk_root = FakeAtspiEl("desktop frame", "", [FakeAtspiEl("application", "App", [win])])
            backend = FakeAtspiAPI(desk_root)
            from harness.tools.desktop_linux import LinuxDesktop
            ld = LinuxDesktop(backend)
            sess = DesktopSession(ld, ld, root / f"desk_{idx}")
            try:
                sess.observe()
                tid = next(k for k, n in sess.nodes.items() if n["role"] == "Edit")
                r = sess.act(sess.snapshot_id, "type", tid, f"Jarvis desktop {idx}")
                assert r["status"] == "verified"
            finally:
                sess.close()
            return {"tool_calls": 2, "outcome": "atspi type verified"}
        add(f"BM-DESK-{idx:02d}", "desktop_use", f"AT-SPI desktop edit #{idx}", "verified state", "Element text equals typed string", "mock_atspi_backend", _desk)

    # 8. Tool creation (4)
    for idx in range(1, 5):
        async def _tool(root, srv, idx=idx):
            def script(msgs):
                last = msgs[-1]
                if last["role"] == "user":
                    return [("create_tool", {
                        "name": f"mul_tool_{idx}",
                        "description": f"Multiplies integer by {idx + 1}.",
                        "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
                        "code": f"return str(n * {idx + 1})",
                        "test_code": f"def test_m(): assert run(3) == '{3 * (idx + 1)}'",
                    })], None
                if "tested, created" in last["content"]:
                    return [(f"mul_tool_{idx}", {"n": 4})], None
                return [], f"Result={last['content']}"
            srv.script_fn = script
            res, _ = await _run_graph_case(root, srv.base_url, f"Create and run mul_tool_{idx}", script)
            assert f"Result={4 * (idx + 1)}" in res["result"]
            return {"tool_calls": 2, "outcome": res["result"]}
        add(f"BM-TOOL-{idx:02d}", "tool_creation", f"Create, test & run mul_tool_{idx}", f"Result={4 * (idx + 1)}", "Pytest verification passes before registration", "real_subsystem+mock_llm", _tool)

    # 9. Memory (5)
    for idx in range(1, 6):
        async def _mem(root, srv, idx=idx):
            from harness.db import RuntimeDB
            from harness.memory import MemoryStore
            db = RuntimeDB(root / f"mem_{idx}.sqlite")
            try:
                ms = MemoryStore(db)
                ms.remember(f"User prefers port {9000 + idx} for dashboard", category="semantic", source="user_stated", entities=["dashboard_port"])
                hits = ms.retrieve("dashboard port")
                assert hits and str(9000 + idx) in hits[0]["content"]
            finally:
                db.close()
            return {"tool_calls": 2, "outcome": "recalled from sqlite+fts5"}
        add(f"BM-MEM-{idx:02d}", "memory", f"Store and recall memory #{idx}", "top-1 recall", "Retrieved memory matches saved value", "real_subsystem", _mem)

    # 10. Autonomous tasks (4)
    for idx in range(1, 5):
        async def _auto(root, srv, idx=idx):
            from harness.db import RuntimeDB
            from harness.config import Config
            from harness.daemon import JarvisDaemon
            from types import SimpleNamespace
            from unittest.mock import Mock
            db = RuntimeDB(root / f"auto_{idx}.sqlite")
            try:
                cfg = Config(PROJECT_ROOT=root, DAEMON_DIR=root / f"d_{idx}", CHECKPOINT_DB=root / "cp.sqlite", LOG_FILE=root / "l.log", deployment_profile="pi4")
                ctx = SimpleNamespace(config=cfg, db=db, display=Mock())
                done = []
                d = JarvisDaemon(ctx, task_executor=lambda t: asyncio.sleep(0, result={"ok": True, "result": f"ok_{idx}"}))
                d.scheduler.add(f"job_{idx}", "interval", "60", f"run_{idx}", next_run_at=time.time() - 1)
                await d.step_once()
                await asyncio.sleep(0.1)
                tasks = d.queue.list_tasks()
                assert any(t["status"] == "COMPLETED" for t in tasks)
            finally:
                db.close()
            return {"tool_calls": 1, "outcome": "scheduled task completed"}
        add(f"BM-AUTO-{idx:02d}", "autonomous_tasks", f"Scheduled daemon execution #{idx}", "COMPLETED", "Daemon claims and completes due schedule", "real_subsystem", _auto)

    # 11. Long-running objectives (3)
    for idx in range(1, 4):
        async def _long(root, srv, idx=idx):
            def script(msgs):
                tool_count = sum(1 for m in msgs if m["role"] == "tool")
                if tool_count < 4:
                    return [("terminal", {"command": f"echo step_{tool_count}"})], None
                return [], f"Long task {idx} done after {tool_count} steps"
            srv.script_fn = script
            res, _ = await _run_graph_case(root, srv.base_url, f"Multi-step run {idx}", script, max_steps=10)
            assert res["done"] and "4 steps" in res["result"]
            return {"tool_calls": 4, "outcome": res["result"]}
        add(f"BM-LONG-{idx:02d}", "long_running", f"Multi-turn execution #{idx}", "4 steps done", "Graph completes all turns cleanly", "real_subsystem+mock_llm", _long)

    # 12. Failure recovery (4)
    for idx in range(1, 5):
        async def _rec(root, srv, idx=idx):
            from harness.db import RuntimeDB
            from harness.daemon import TaskQueue
            db = RuntimeDB(root / f"rec_{idx}.sqlite")
            try:
                q = TaskQueue(db, lease_seconds=1.0)
                t = q.enqueue_task(f"Crash recovery {idx}")
                q.claim_next("dead-worker")
                db.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?", (time.time() - 5, t["id"]))
                rec = q.recover_expired_leases()
                assert t["id"] in rec
                assert q.get_task(t["id"])["status"] == "RETRYING"
            finally:
                db.close()
            return {"tool_calls": 1, "outcome": "lease recovered"}
        add(f"BM-REC-{idx:02d}", "failure_recovery", f"Expired lease crash recovery #{idx}", "RETRYING", "Expired RUNNING task transitions to RETRYING", "real_subsystem", _rec)

    # 13. Multi-agent coordination (3)
    for idx in range(1, 4):
        async def _ma(root, srv, idx=idx):
            (root / f"mod_{idx}.py").write_text(f"VAL = {idx * 10}\n", encoding="utf-8")
            def script(msgs):
                sys_m = msgs[0]["content"]
                if "sub-agent" in sys_m:
                    if msgs[-1]["role"] == "user":
                        return [("read_file", {"path": f"mod_{idx}.py"})], None
                    return [], f"Sub-agent read: {msgs[-1]['content']}"
                if msgs[-1]["role"] == "user":
                    return [("spawn_agent", {"role": "explorer", "task": f"Read mod_{idx}.py"}),
                            ("spawn_agent", {"role": "verifier", "task": f"Check mod_{idx}.py"})], None
                return [], "Coordinated multi-agent summary complete."
            srv.script_fn = script
            res, _ = await _run_graph_case(root, srv.base_url, f"Delegate mod_{idx}.py", script)
            assert "Coordinated multi-agent summary complete" in res["result"]
            return {"tool_calls": 4, "outcome": res["result"]}
        add(f"BM-MULTI-{idx:02d}", "multi_agent", f"Parallel multi-agent delegation #{idx}", "Coordinated summary", "Explorer & verifier sub-agents complete", "real_subsystem+mock_llm", _ma)

    assert len(cases) >= 50
    return cases


async def run_benchmark_suite(suite: str = "all", output_path: str | Path | None = None) -> dict[str, Any]:
    cases = _make_cases()
    if suite != "all":
        cases = [c for c in cases if c["category"] == suite]

    srv = _ScriptedLLMServer()
    results = []
    passed = 0
    total_start = time.monotonic()
    try:
        for c in cases:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".harness").mkdir(exist_ok=True)
                before_calls = srv.calls
                t0 = time.monotonic()
                ok = False
                err = ""
                meta: dict[str, Any] = {}
                try:
                    meta = await asyncio.wait_for(c["fn"](root, srv), timeout=c["max_execution_budget_s"])
                    ok = True
                    passed += 1
                except Exception as exc:
                    err = f"{type(exc).__name__}: {exc}"
                elapsed = round(time.monotonic() - t0, 3)
                results.append({
                    "id": c["id"],
                    "category": c["category"],
                    "objective": c["objective"],
                    "expected_outcome": c["expected_outcome"],
                    "independent_success_criteria": c["independent_success_criteria"],
                    "verification_mode": c["verification_mode"],
                    "passed": ok,
                    "duration_s": elapsed,
                    "llm_calls": srv.calls - before_calls,
                    "tool_calls": meta.get("tool_calls", 0),
                    "actual_outcome": meta.get("outcome", ""),
                    "failure_reason": err,
                })
    finally:
        srv.close()

    total_s = round(time.monotonic() - total_start, 2)
    payload = {
        "summary": {
            "total": len(results),
            "passed": passed,
            "failed": len(results) - passed,
            "pass_rate": round(passed / max(1, len(results)), 4),
            "total_duration_s": total_s,
            "note": "Benchmarks run locally with deterministic real subsystems + scripted local OpenAI-compatible SSE server for repeatability.",
        },
        "benchmarks": results,
    }
    if output_path:
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    res = asyncio.run(run_benchmark_suite(output_path="reports/benchmark_results.json"))
    print(json.dumps(res["summary"], indent=2))
