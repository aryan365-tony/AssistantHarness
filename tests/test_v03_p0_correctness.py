"""P0 verification, executable DAG plans, task context isolation, atomic scheduling, fencing, cancellation."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from harness.config import Config
from harness.contracts import (
    CancellationToken,
    ObjectiveStatus,
    SuccessCriterion,
    ToolStatus,
    classify_tool_output,
)
from harness.ctx import CURRENT_TASK_CTX, HarnessContext
from harness.daemon import JarvisDaemon, TaskQueue
from harness.db import RuntimeDB
from harness.orchestrator import ExecutablePlan, PlanStep, verify_completion
from harness.scheduler import Scheduler
from harness.tools.filesystem import make_filesystem_tools
from harness.tools.registry import ToolRegistry
from harness.tools.terminal import make_terminal_tools


def _tc(name: str, args: dict, cid: str) -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class V03P0CorrectnessTests(unittest.IsolatedAsyncioTestCase):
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
            STATE_FILE=self.root / "state.json",
            LOG_FILE=self.root / "jarvis.log",
            DAEMON_DIR=self.root / "daemon",
            deployment_profile="pi4",
            max_concurrent_tasks=2,
            timezone="UTC",
        )

    def test_11_mandatory_p0_verification_failure_cases(self):
        # 1. Command exits with code 1
        v1 = verify_completion(
            [{"role": "assistant", "content": None, "tool_calls": [_tc("terminal", {"command": "false"}, "c1")]},
             {"role": "tool", "tool_call_id": "c1", "content": "--- exit code: 1 ---"}],
            "I succeeded!",
        )
        self.assertNotEqual(v1["objective_status"], ObjectiveStatus.COMPLETED_VERIFIED.value)
        self.assertEqual(v1["tool_failures"], 1)
        self.assertFalse(v1["has_evidence"])

        # 2. Tool result is missing
        v2 = verify_completion(
            [{"role": "assistant", "content": None, "tool_calls": [_tc("write_file", {"path": "x.txt"}, "c1")]}],
            "File written!",
        )
        self.assertEqual(v2["missing_results"], 1)
        self.assertNotEqual(v2["objective_status"], ObjectiveStatus.COMPLETED_VERIFIED.value)
        self.assertFalse(v2["has_evidence"])

        # 3. Tool reports success, expected artifact missing
        v3 = verify_completion(
            [{"role": "assistant", "content": None, "tool_calls": [_tc("write_file", {"path": "missing.txt"}, "c1")]},
             {"role": "tool", "tool_call_id": "c1", "content": "Wrote 10 chars to missing.txt"}],
            "Done.",
            criteria=[SuccessCriterion(kind="file_exists", target="missing.txt")],
            workspace=self.root,
        )
        self.assertNotEqual(v3["objective_status"], ObjectiveStatus.COMPLETED_VERIFIED.value)

        # 4. Artifact exists with incorrect contents
        (self.root / "bad.txt").write_text("wrong data", encoding="utf-8")
        v4 = verify_completion(
            [{"role": "assistant", "content": None, "tool_calls": [_tc("write_file", {"path": "bad.txt"}, "c1")]},
             {"role": "tool", "tool_call_id": "c1", "content": "Wrote 10 chars to bad.txt"}],
            "Done.",
            criteria=[SuccessCriterion(kind="file_contains", target="bad.txt", expected="expected_token")],
            workspace=self.root,
        )
        self.assertNotEqual(v4["objective_status"], ObjectiveStatus.COMPLETED_VERIFIED.value)

        # 5. Worker crashes during tool execution (empty/exception output)
        e5 = classify_tool_output("terminal", "", exc=RuntimeError("worker crashed"))
        self.assertEqual(e5.status, ToolStatus.FAILED.value)

        # 6. Tool times out
        v6 = verify_completion(
            [{"role": "assistant", "content": None, "tool_calls": [_tc("terminal", {"command": "sleep 9"}, "c1")]},
             {"role": "tool", "tool_call_id": "c1", "content": "--- TIMEOUT after 1s ---\nKilled."}],
            "Completed.",
        )
        self.assertEqual(v6["objective_status"], ObjectiveStatus.FAILED.value)

        # 7. Tool returns malformed/error JSON payload
        e7 = classify_tool_output("browser_act", '{"ok": false, "error": "selector missing"}')
        self.assertEqual(e7.status, ToolStatus.FAILED.value)

        # 8. Tool is cancelled
        v8 = verify_completion([], "Cancelled", cancelled=True)
        self.assertEqual(v8["objective_status"], ObjectiveStatus.CANCELLED.value)

        # 9. Dependent task fails (via TaskQueue)
        q = TaskQueue(self.db)
        t_a = q.enqueue_task("Parent")
        t_b = q.enqueue_task("Child", depends_on=[t_a["id"]])
        q.claim_next("w1")
        q.transition(t_a["id"], "FAILED", error="boom")
        q.propagate_dependency_failures()
        self.assertEqual(q.get_task(t_b["id"])["status"], "FAILED")

        # 10. LLM incorrectly claims completion with 0 tools when criteria require artifact
        v10 = verify_completion(
            [{"role": "user", "content": "Create out.txt"}],
            "I have created out.txt and verified everything!",
            criteria=[SuccessCriterion(kind="file_exists", target="out.txt")],
            workspace=self.root,
        )
        self.assertEqual(v10["objective_status"], ObjectiveStatus.FAILED.value)

        # 11. Browser/desktop action executes but desired UI state is unchanged
        e11 = classify_tool_output("desktop_act", '{"status": "dispatched_unverified", "detail": "state unchanged"}')
        self.assertEqual(e11.status, ToolStatus.UNKNOWN.value)
        self.assertFalse(e11.ok)

    async def test_executable_dag_parallel_conditional_cycles_and_revision(self):
        # Cycle rejected
        with self.assertRaisesRegex(ValueError, "Cycle"):
            ExecutablePlan([
                PlanStep(id="a", objective="A", depends_on=["b"]),
                PlanStep(id="b", objective="B", depends_on=["a"]),
            ])

        order = []
        async def runner(step: PlanStep, inputs: dict[str, str]):
            order.append(step.id)
            if step.id == "s1":
                await asyncio.sleep(0.03)
                return {"ok": True, "result": "r1"}
            if step.id == "s2":
                await asyncio.sleep(0.03)
                return {"ok": False, "error": "s2 failed"}
            if step.id == "s3_recover":
                return {"ok": True, "result": f"recovered from {inputs}"}
            return {"ok": True, "result": f"done:{step.id}"}

        plan = ExecutablePlan([
            PlanStep(id="s1", objective="Step 1"),
            PlanStep(id="s2", objective="Step 2", max_retries=0),
            PlanStep(id="s3_recover", objective="Recover", depends_on=["s2"], condition="on_failure:s2"),
            PlanStep(id="s4_after_s2", objective="Needs s2", depends_on=["s2"]),
            PlanStep(id="s5_after_s1", objective="Needs s1", depends_on=["s1"], input_refs=["s1"]),
        ])
        res = await plan.execute(runner, max_concurrency=2)
        self.assertEqual(plan.get("s1").status, "COMPLETED")
        self.assertEqual(plan.get("s2").status, "FAILED")
        self.assertEqual(plan.get("s3_recover").status, "COMPLETED")
        self.assertEqual(plan.get("s4_after_s2").status, "SKIPPED")
        self.assertEqual(plan.get("s5_after_s1").status, "COMPLETED")
        self.assertEqual(res["objective_status"], ObjectiveStatus.PARTIALLY_COMPLETED.value)

        # Revise preserving completed
        plan.revise_preserving_completed([
            PlanStep(id="s1", objective="Changed text should be ignored"),
            PlanStep(id="s6", objective="New follow-up", depends_on=["s1"]),
        ])
        self.assertEqual(plan.get("s1").status, "COMPLETED")
        self.assertEqual(plan.get("s6").status, "PENDING")

    async def test_concurrent_task_context_isolation(self):
        dir_a = self.root / "ws_a"
        dir_b = self.root / "ws_b"
        dir_a.mkdir()
        dir_b.mkdir()
        reg = ToolRegistry()
        for t in make_filesystem_tools(self.root):
            reg.register(t)
        mgr, term_tools = make_terminal_tools(self.root, db=self.db)
        self.addCleanup(mgr.close)
        for t in term_tools:
            reg.register(t)

        base_ctx = HarnessContext(self.cfg, Mock(), Mock(), reg)
        base_ctx.db = self.db

        async def run_isolated(tid: str, wdir: Path, env_val: str, filename: str):
            forked = base_ctx.fork_for_task(
                task_id=tid, working_dir=wdir, env_overrides={"JARVIS_TASK_TAG": env_val}
            )
            tok = CURRENT_TASK_CTX.set(forked.task_ctx)
            try:
                await reg.get("write_file").ainvoke({"path": filename, "content": env_val})
                await asyncio.sleep(0.02)
                out = await reg.get("terminal").ainvoke({"command": "pwd && echo TAG=$JARVIS_TASK_TAG"})
                return out, forked
            finally:
                CURRENT_TASK_CTX.reset(tok)

        (out_a, ctx_a), (out_b, ctx_b) = await asyncio.gather(
            run_isolated("tA", dir_a, "VAL_A", "only_a.txt"),
            run_isolated("tB", dir_b, "VAL_B", "only_b.txt"),
        )
        self.assertIn("ws_a", out_a)
        self.assertIn("TAG=VAL_A", out_a)
        self.assertIn("ws_b", out_b)
        self.assertIn("TAG=VAL_B", out_b)
        self.assertTrue((dir_a / "only_a.txt").exists() and not (dir_b / "only_a.txt").exists())
        self.assertTrue((dir_b / "only_b.txt").exists() and not (dir_a / "only_b.txt").exists())
        self.assertNotEqual(ctx_a.state_file, ctx_b.state_file)

    def test_atomic_scheduling_and_fencing_and_reconciliation(self):
        sched = Scheduler(self.db, default_timezone="UTC")
        s = sched.add("atomic-job", "interval", "60", "Do check", next_run_at=time.time() - 1)
        created = sched.collect_and_enqueue_due()
        self.assertEqual(len(created), 1)
        # Running again immediately creates 0 duplicates
        self.assertEqual(sched.collect_and_enqueue_due(), [])

        # Fencing: w1 claims task (fencing_token=1), lease expires, w2 claims (fencing_token=2)
        q = TaskQueue(self.db, lease_seconds=5.0)
        t = q.enqueue_task("Fenced job", priority=10)
        c1 = q.claim_next("worker-1")
        self.assertEqual(c1["id"], t["id"])
        self.assertEqual(c1["fencing_token"], 1)
        self.db.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?", (time.time() - 10, t["id"]))
        q.recover_expired_leases()
        c2 = q.claim_next("worker-2")
        self.assertEqual(c2["lease_owner"], "worker-2")
        self.assertGreater(c2["fencing_token"], c1["fencing_token"])
        # Stale worker-1 is fenced out!
        self.assertFalse(q.transition(t["id"], "COMPLETED", result="stale", expected_owner="worker-1", expected_fencing_token=1))
        self.assertTrue(q.transition(t["id"], "COMPLETED", result="fresh", expected_owner="worker-2", expected_fencing_token=c2["fencing_token"]))

        # Side-effect reconciliation for write_file
        (self.root / "written.txt").write_text("exact", encoding="utf-8")
        self.db.execute(
            "INSERT INTO execution_records(execution_id, task_id, tool_name, args_hash, status, repeatability, intent_payload, started_at) "
            "VALUES ('rec-w1', ?, 'write_file', 'h1', 'started', 'idempotent_write', ?, ?)",
            (t["id"], json.dumps({"path": "written.txt", "content": "exact"}), time.time()),
        )
        self.db.execute(
            "INSERT INTO execution_records(execution_id, task_id, tool_name, args_hash, status, repeatability, intent_payload, started_at) "
            "VALUES ('rec-t1', ?, 'terminal', 'h2', 'started', 'non_idempotent', ?, ?)",
            (t["id"], json.dumps({"command": "rm -f foo"}), time.time()),
        )
        recs = q.reconcile_incomplete_executions(workspace=self.root)
        by_id = {r["execution_id"]: r["reconciled_status"] for r in recs}
        self.assertEqual(by_id["rec-w1"], "reconciled_applied")
        self.assertEqual(by_id["rec-t1"], "reconciliation_required")

    async def test_real_end_to_end_cancellation_and_event_to_objective(self):
        ctx = HarnessContext(self.cfg, Mock(), Mock(), ToolRegistry())
        ctx.db = self.db
        started_ev = asyncio.Event()
        marker = self.root / "should_not_exist.txt"

        async def slow_executor(task):
            started_ev.set()
            await asyncio.sleep(10.0)
            marker.write_text("bad", encoding="utf-8")
            return {"ok": True, "result": "done"}

        daemon = JarvisDaemon(ctx, task_executor=slow_executor)
        t = daemon.queue.enqueue_task("Slow cancellable task")
        await daemon.step_once()
        await asyncio.wait_for(started_ev.wait(), timeout=2.0)

        cancelled = await daemon.cancel_task(t["id"], timeout=2.0)
        self.assertTrue(cancelled)
        self.assertEqual(daemon.queue.get_task(t["id"])["status"], "CANCELLED")
        self.assertFalse(marker.exists())

        # Event -> Objective -> Task -> Execution -> Verified Artifact
        watch_dir = self.root / "inbox"
        watch_dir.mkdir()
        daemon.events.add_directory_watch(watch_dir, interval=0.0)
        daemon.events.subscriptions.add(
            "process-drop", "file.changed", "Process dropped file",
            source="watcher", filter_spec={"directory": str(watch_dir)},
        )

        async def event_executor(task):
            out_file = self.root / "processed_event.txt"
            out_file.write_text(task["title"], encoding="utf-8")
            return {"ok": True, "result": "processed", "objective_status": ObjectiveStatus.COMPLETED_VERIFIED.value}

        daemon.task_executor = event_executor
        (watch_dir / "new.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        res = await daemon.step_once()
        self.assertEqual(res["events"], 1)
        self.assertEqual(res["claimed"], 1)
        await asyncio.sleep(0.15)
        self.assertTrue((self.root / "processed_event.txt").exists())


if __name__ == "__main__":
    unittest.main()
