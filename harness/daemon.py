"""Persistent 24/7 JARVIS daemon: fenced leases, real cancellation, reconciliation, failure recovery."""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from .contracts import (
    CancellationToken,
    ObjectiveStatus,
    TERMINAL_TASK_STATUSES,
    TaskStatus,
    VALID_TASK_TRANSITIONS,
)
from .ctx import CURRENT_TASK_CTX
from .events import EventBus, NotificationManager
from .resources import ResourceManager, configure_rotating_logger
from .scheduler import Scheduler

TASK_STATES = tuple(s.value for s in TaskStatus)
TERMINAL_STATES = TERMINAL_TASK_STATUSES


def classify_failure(error_text: str) -> str:
    low = (error_text or "").lower()
    if any(k in low for k in ("timeout", "timed out", "connection reset", "connecterror", "dns", "network")):
        return "transient_network"
    if any(k in low for k in ("503", "502", "504", "429", "rate limit", "provider", "circuit")):
        return "provider_outage"
    if any(k in low for k in ("json", "structured output", "invalid tool arguments")):
        return "invalid_llm_output"
    if any(k in low for k in ("modulenotfounderror", "no module named", "not installed", "missing python dependencies")):
        return "missing_dependency"
    if any(k in low for k in ("out of memory", "memoryerror", "disk", "no space left")):
        return "resource_exhaustion"
    if any(k in low for k in ("at-spi", "display", "x11", "wayland", "desktop worker")):
        return "desktop_unavailable"
    if any(k in low for k in ("playwright", "browser", "chromium")):
        return "browser_failure"
    if any(k in low for k in ("invalid", "validationerror", "syntaxerror", "valueerror")):
        return "invalid_input"
    if any(k in low for k in ("conflict", "already exists", "stale")):
        return "external_conflict"
    return "tool_failure"


class RecoveryManager:
    """Chooses backoff, deferral, or permanent failure based on failure classification."""

    @staticmethod
    def decide(failure_class: str, attempt: int, max_attempts: int) -> dict[str, Any]:
        if failure_class in {"invalid_input", "missing_dependency"}:
            return {"retry": False, "delay_seconds": 0.0, "strategy": "fail_fast_notify"}
        if attempt >= max_attempts:
            return {"retry": False, "delay_seconds": 0.0, "strategy": "budget_exhausted"}
        if failure_class in {"transient_network", "provider_outage"}:
            return {"retry": True, "delay_seconds": min(120.0, 2.0 * (2 ** attempt)), "strategy": "exponential_backoff"}
        if failure_class == "resource_exhaustion":
            return {"retry": True, "delay_seconds": 30.0, "strategy": "defer_for_resources"}
        return {"retry": True, "delay_seconds": min(30.0, 2.0 * attempt), "strategy": "replan_retry"}


class TaskQueue:
    """SQLite-backed durable 15-state task machine with ownership fencing, dependencies, and reconciliation."""

    def __init__(self, db: Any, lease_seconds: float = 120.0):
        self.db = db
        self.lease_seconds = lease_seconds

    def create_objective(
        self,
        title: str,
        description: str = "",
        *,
        source: str = "cli",
        priority: int = 5,
        thread_id: str = "",
        project_root: str = "",
        criteria: list[dict[str, Any]] | None = None,
        retry_budget: int = 3,
        execution_budget: int = 80,
    ) -> dict[str, Any]:
        oid = f"obj-{uuid.uuid4().hex[:10]}"
        now = time.time()
        self.db.execute(
            "INSERT INTO objectives(id, title, description, source, status, priority, thread_id, project_root, "
            "criteria_json, retry_budget, execution_budget, trigger_source, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'CREATED', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (oid, title, description, source, priority, thread_id, project_root,
             json.dumps(criteria or []), int(retry_budget), int(execution_budget), source, now, now),
        )
        return self.get_objective(oid)  # type: ignore[return-value]

    def get_objective(self, objective_id: str) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM objectives WHERE id=?", (objective_id,))

    def enqueue_task(
        self,
        title: str,
        *,
        objective_id: str = "",
        parent_task_id: str = "",
        payload: dict[str, Any] | None = None,
        priority: int = 5,
        kind: str = "agent",
        target_device: str = "local",
        max_attempts: int = 3,
        deadline: float | None = None,
        depends_on: list[str] | None = None,
        dedupe_key: str = "",
        auto_queue: bool = True,
    ) -> dict[str, Any]:
        if dedupe_key:
            existing = self.db.query_one(
                "SELECT * FROM tasks WHERE dedupe_key=? AND status NOT IN ('COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED')",
                (dedupe_key,),
            )
            if existing is not None:
                return existing

        tid = f"task-{uuid.uuid4().hex[:10]}"
        now = time.time()
        status = "QUEUED" if auto_queue else "CREATED"
        with self.db.session() as conn:
            conn.execute(
                "INSERT INTO tasks(id, objective_id, parent_task_id, title, payload, status, priority, kind, "
                "target_device, attempts, max_attempts, retry_after, deadline, dedupe_key, fencing_token, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?, 0, ?, ?)",
                (
                    tid, objective_id, parent_task_id, title, json.dumps(payload or {}),
                    status, priority, kind, target_device, max_attempts, deadline, dedupe_key, now, now,
                ),
            )
            for dep in depends_on or []:
                conn.execute(
                    "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_task_id) VALUES (?, ?)",
                    (tid, dep),
                )
        return self.get_task(tid)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def list_tasks(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if status:
            return self.db.query(
                "SELECT * FROM tasks WHERE status=? ORDER BY priority DESC, created_at DESC LIMIT ?",
                (status, limit),
            )
        return self.db.query("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))

    def dependencies_for(self, task_id: str) -> list[dict[str, Any]]:
        return self.db.query(
            "SELECT t.id, t.title, t.status FROM task_dependencies d "
            "JOIN tasks t ON d.depends_on_task_id = t.id WHERE d.task_id=?",
            (task_id,),
        )

    def transition(
        self,
        task_id: str,
        status: str,
        *,
        result: str | None = None,
        error: str | None = None,
        checkpoint: dict[str, Any] | None = None,
        expected_owner: str | None = None,
        expected_fencing_token: int | None = None,
    ) -> bool:
        if status not in TASK_STATES:
            raise ValueError(f"Invalid task state: {status}")
        row = self.get_task(task_id)
        if row is None:
            return False
        cur_status = row["status"]
        if cur_status != status and status not in VALID_TASK_TRANSITIONS.get(cur_status, frozenset()):
            raise ValueError(f"Invalid transition {cur_status} -> {status} for task {task_id}")
        if expected_owner is not None and row.get("lease_owner") != expected_owner:
            return False
        if expected_fencing_token is not None and int(row.get("fencing_token", 0)) != int(expected_fencing_token):
            return False

        now = time.time()
        completed_at = now if status in TERMINAL_STATES else None
        fields = ["status=?", "updated_at=?"]
        params: list[Any] = [status, now]
        if result is not None:
            fields.append("result=?")
            params.append(result)
        if error is not None:
            fields.append("error=?")
            params.append(error)
        if checkpoint is not None:
            fields.append("checkpoint=?")
            params.append(json.dumps(checkpoint))
        if completed_at is not None:
            fields.append("completed_at=?")
            params.append(completed_at)
            fields.append("lease_owner=''")
            fields.append("lease_expires_at=0")
        params.append(task_id)

        where = "id=?"
        if expected_fencing_token is not None:
            where += " AND fencing_token=?"
            params.append(int(expected_fencing_token))
        return self.db.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE {where}", tuple(params)) > 0

    def propagate_dependency_failures(self) -> int:
        rows = self.db.query(
            "SELECT DISTINCT d.task_id, t2.id AS dep_id, t2.status AS dep_status "
            "FROM task_dependencies d "
            "JOIN tasks t1 ON d.task_id = t1.id "
            "JOIN tasks t2 ON d.depends_on_task_id = t2.id "
            "WHERE t1.status IN ('CREATED', 'QUEUED', 'WAITING', 'RETRYING', 'BLOCKED') "
            "AND t2.status IN ('FAILED', 'CANCELLED')"
        )
        for r in rows:
            self.transition(
                r["task_id"],
                "FAILED",
                error=f"Upstream dependency {r['dep_id']} ended with status {r['dep_status']}.",
            )
        return len(rows)

    def claim_next(self, worker_id: str) -> dict[str, Any] | None:
        self.propagate_dependency_failures()
        now = time.time()
        # Expire overdue tasks before claiming
        overdue = self.db.query(
            "SELECT id FROM tasks WHERE status IN ('QUEUED', 'RETRYING', 'WAITING') AND deadline IS NOT NULL AND deadline <= ?",
            (now,),
        )
        for r in overdue:
            self.transition(r["id"], "FAILED", error="Task deadline expired before execution.")

        candidates = self.db.query(
            "SELECT * FROM tasks WHERE status IN ('QUEUED', 'RETRYING') AND retry_after <= ? "
            "AND (deadline IS NULL OR deadline > ?) "
            "ORDER BY priority DESC, created_at ASC LIMIT 25",
            (now, now),
        )
        for row in candidates:
            deps = self.dependencies_for(row["id"])
            if any(d["status"] != "COMPLETED" for d in deps):
                continue
            with self.db.session() as conn:
                cur = conn.execute(
                    "UPDATE tasks SET status='RUNNING', lease_owner=?, lease_expires_at=?, heartbeat_at=?, "
                    "attempts=attempts+1, fencing_token=fencing_token+1, updated_at=? "
                    "WHERE id=? AND status IN ('QUEUED', 'RETRYING') AND fencing_token=?",
                    (worker_id, now + self.lease_seconds, now, now, row["id"], int(row.get("fencing_token", 0))),
                )
                if cur.rowcount == 1:
                    fetched = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
                    return dict(fetched) if fetched is not None else None
        return None

    def heartbeat(self, task_id: str, worker_id: str, fencing_token: int | None = None) -> bool:
        now = time.time()
        if fencing_token is not None:
            return self.db.execute(
                "UPDATE tasks SET heartbeat_at=?, lease_expires_at=?, updated_at=? "
                "WHERE id=? AND lease_owner=? AND fencing_token=? AND status='RUNNING'",
                (now, now + self.lease_seconds, now, task_id, worker_id, int(fencing_token)),
            ) > 0
        return self.db.execute(
            "UPDATE tasks SET heartbeat_at=?, lease_expires_at=?, updated_at=? "
            "WHERE id=? AND lease_owner=? AND status='RUNNING'",
            (now, now + self.lease_seconds, now, task_id, worker_id),
        ) > 0

    def recover_expired_leases(self) -> list[str]:
        now = time.time()
        stale = self.db.query(
            "SELECT * FROM tasks WHERE status IN ('RUNNING', 'PLANNING', 'VERIFYING') "
            "AND lease_expires_at > 0 AND lease_expires_at < ?",
            (now,),
        )
        recovered: list[str] = []
        for r in stale:
            fence = int(r.get("fencing_token", 0))
            if int(r["attempts"]) >= int(r["max_attempts"]):
                self.transition(
                    r["id"], "FAILED",
                    error="Expired execution lease after max attempts.",
                    expected_fencing_token=fence,
                )
            else:
                self.db.execute(
                    "UPDATE tasks SET status='RETRYING', retry_after=?, lease_owner='', lease_expires_at=0, "
                    "fencing_token=fencing_token+1, error='Recovered from expired lease', updated_at=? "
                    "WHERE id=? AND fencing_token=?",
                    (now, now, r["id"], fence),
                )
            recovered.append(r["id"])
        return recovered

    def cancel(self, task_id: str) -> bool:
        """Database-level cancel for inactive tasks; active tasks should go through JarvisDaemon.cancel_task()."""
        row = self.get_task(task_id)
        if not row or row["status"] in TERMINAL_STATES:
            return False
        if row["status"] == "RUNNING":
            self.transition(task_id, "CANCELLING", error="Cancellation requested.")
        self.transition(task_id, "CANCELLED", error="Cancelled by user/runtime.")
        self.propagate_dependency_failures()
        return True

    def pause(self, task_id: str) -> bool:
        row = self.get_task(task_id)
        if not row or row["status"] in TERMINAL_STATES:
            return False
        self.transition(task_id, "PAUSED")
        return True

    def resume(self, task_id: str) -> bool:
        row = self.get_task(task_id)
        if not row or row["status"] != "PAUSED":
            return False
        self.transition(task_id, "QUEUED")
        return True

    def retry(self, task_id: str) -> bool:
        row = self.get_task(task_id)
        if not row or row["status"] not in {"FAILED", "PARTIAL"}:
            return False
        return self.transition(task_id, "RETRYING", error="")

    def reconcile_incomplete_executions(self, workspace: Path | None = None) -> list[dict[str, Any]]:
        """Inspect incomplete execution intent records against actual external state rather than guessing."""
        rows = self.db.query("SELECT * FROM execution_records WHERE status='started' AND reconciled=0")
        now = time.time()
        reconciled_list: list[dict[str, Any]] = []
        for r in rows:
            rep = r.get("repeatability") or "unknown"
            tool = r["tool_name"]
            new_status = "unknown"
            note = "Outcome unknown after worker crash."
            try:
                intent = json.loads(r.get("intent_payload") or "{}")
            except ValueError:
                intent = {}

            if rep == "idempotent_read":
                new_status = "reconciled_safe_retry"
                note = "Read-only tool; safe to retry."
            elif rep == "idempotent_write" and tool == "write_file" and intent.get("path"):
                p = Path(intent["path"])
                if not p.is_absolute() and workspace is not None:
                    p = workspace / p
                if p.exists() and p.is_file():
                    expected_content = intent.get("content", "")
                    actual = p.read_text(encoding="utf-8", errors="replace")
                    if actual == expected_content:
                        new_status = "reconciled_applied"
                        note = f"Verified file {p} already has expected content."
                    else:
                        new_status = "reconciled_partial_conflict"
                        note = f"File {p} exists with different content."
                else:
                    new_status = "reconciled_not_applied"
                    note = f"Target file {p} does not exist; write did not commit."
            elif rep == "non_idempotent":
                new_status = "reconciliation_required"
                note = f"Non-idempotent operation '{tool}' crashed mid-flight; reconcile state before retrying."

            self.db.execute(
                "UPDATE execution_records SET status=?, output=?, reconciled=1, finished_at=? WHERE execution_id=?",
                (new_status, note, now, r["execution_id"]),
            )
            r["reconciled_status"] = new_status
            r["reconciled_note"] = note
            reconciled_list.append(r)
        return reconciled_list


class JarvisDaemon:
    """Persistent 24/7 assistant runtime with fenced leases, real cancellation, atomic scheduling & event triggers."""

    def __init__(
        self,
        ctx: Any,
        *,
        task_executor: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    ):
        self.ctx = ctx
        self.db = ctx.db
        self.config = ctx.config
        self.queue = TaskQueue(self.db)
        self.scheduler = Scheduler(self.db, default_timezone=self.config.get("timezone", "local"))
        self.events = getattr(ctx, "events", None) or EventBus(self.db)
        self.notifications = NotificationManager(self.db)
        self.resources = ResourceManager(self.config, self.db)
        self.task_executor = task_executor
        self.worker_id = f"jarvis-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.daemon_dir = Path(self.config.DAEMON_DIR)
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = self.daemon_dir / "daemon.pid"
        self.status_file = self.daemon_dir / "status.json"
        self.logger = configure_rotating_logger(Path(self.config.LOG_FILE))
        self._stop_event = asyncio.Event()
        self._active_tasks: dict[str, asyncio.Task] = {}
        self._cancel_tokens: dict[str, CancellationToken] = {}
        self.started_at: float | None = None
        self.recovered_on_boot: dict[str, Any] = {}

    def acquire_single_instance(self) -> None:
        if self.pid_file.exists():
            try:
                old_pid = int(self.pid_file.read_text().strip())
                if old_pid != os.getpid():
                    os.kill(old_pid, 0)
                    raise RuntimeError(f"JARVIS daemon is already running (PID {old_pid}).")
            except (ProcessLookupError, ValueError):
                pass
        self.pid_file.write_text(str(os.getpid()), encoding="utf-8")

    def release_single_instance(self) -> None:
        try:
            if self.pid_file.exists() and self.pid_file.read_text().strip() == str(os.getpid()):
                self.pid_file.unlink(missing_ok=True)
        except OSError:
            pass

    @classmethod
    def read_status(cls, daemon_dir: Path) -> dict[str, Any]:
        pid_file = Path(daemon_dir) / "daemon.pid"
        status_file = Path(daemon_dir) / "status.json"
        running = False
        pid = None
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                os.kill(pid, 0)
                running = True
            except Exception:
                running = False
        data = {}
        if status_file.exists():
            try:
                data = json.loads(status_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"running": running, "pid": pid, **data}

    def _write_status(self, extra: dict[str, Any] | None = None) -> None:
        snap = self.resources.snapshot()
        payload = {
            "worker_id": self.worker_id,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "uptime_s": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
            "active_tasks": len(self._active_tasks),
            "resources": snap,
            "recovered_on_boot": self.recovered_on_boot,
            "updated_at": time.time(),
        }
        if extra:
            payload.update(extra)
        tmp = self.status_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.status_file)

    async def cancel_task(self, task_id: str, timeout: float = 5.0) -> bool:
        """End-to-end cooperative + async cancellation across graph, sub-agents, and subprocesses."""
        row = self.queue.get_task(task_id)
        if not row or row["status"] in TERMINAL_STATES:
            return False

        tok = self._cancel_tokens.get(task_id)
        active = self._active_tasks.get(task_id)
        if active is not None and not active.done():
            try:
                self.queue.transition(task_id, "CANCELLING", error="Cancellation in progress.")
            except ValueError:
                pass
            if tok is not None:
                tok.cancel("Cancelled by user/runtime")
            active.cancel()
            try:
                await asyncio.wait_for(active, timeout=timeout)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        fresh = self.queue.get_task(task_id)
        if fresh and fresh["status"] not in TERMINAL_STATES:
            self.queue.transition(task_id, "CANCELLED", error="Cancelled by user/runtime.")
        self.queue.propagate_dependency_failures()
        return True

    async def _default_execute_task(self, task: dict[str, Any], cancel_tok: CancellationToken) -> dict[str, Any]:
        payload = json.loads(task.get("payload") or "{}")
        target_device = task.get("target_device") or "local"
        if target_device != "local" and getattr(self.ctx, "remote", None) is not None:
            prompt = payload.get("prompt") or task["title"]
            res = await self.ctx.remote.execute_task(target_device, prompt)
            return {
                "ok": bool(res.get("ok")),
                "result": json.dumps(res),
                "error": res.get("error", ""),
                "objective_status": (
                    ObjectiveStatus.COMPLETED_VERIFIED.value if res.get("ok") else ObjectiveStatus.FAILED.value
                ),
            }

        from .agents import ORCHESTRATOR_PROMPT
        from .cli import configure_session
        from .graph import build_graph
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        prompt = payload.get("prompt") or task["title"]
        thread_id = payload.get("thread_id") or f"task-{task['id']}"
        working_dir = payload.get("working_dir") or str(self.config.PROJECT_ROOT)
        env_overrides = payload.get("env") or {}
        forked = self.ctx.fork_for_task(
            task_id=task["id"],
            objective_id=task.get("objective_id") or "",
            thread_id=thread_id,
            working_dir=working_dir,
            env_overrides=env_overrides,
            cancellation=cancel_tok,
            deadline=task.get("deadline"),
            fencing_token=int(task.get("fencing_token", 0)),
        )
        graph_cfg = configure_session(forked.config, thread_id)
        ctx_token = CURRENT_TASK_CTX.set(forked.task_ctx)
        try:
            async with AsyncSqliteSaver.from_conn_string(str(forked.config.CHECKPOINT_DB)) as cp:
                graph = build_graph(forked, cp)
                existing = await graph.aget_state(graph_cfg)
                if existing and existing.values and existing.next:
                    res = await graph.ainvoke(None, graph_cfg)
                else:
                    messages = [
                        {"role": "system", "content": ORCHESTRATOR_PROMPT},
                        {"role": "user", "content": prompt},
                    ]
                    init_state = {
                        "messages": messages,
                        "task": prompt,
                        "iteration": 0,
                        "done": False,
                        "objective_id": task.get("objective_id") or "",
                        "criteria": payload.get("criteria") or [],
                    }
                    res = await graph.ainvoke(init_state, graph_cfg)
        finally:
            CURRENT_TASK_CTX.reset(ctx_token)

        obj_status = res.get("objective_status", ObjectiveStatus.COMPLETED_UNVERIFIED.value)
        ver = res.get("verification", {})
        ok = bool(res.get("done", False)) and obj_status in {
            ObjectiveStatus.COMPLETED_VERIFIED.value,
            ObjectiveStatus.COMPLETED_UNVERIFIED.value,
        } and ver.get("tool_failures", 0) == 0
        return {
            "ok": ok,
            "result": str(res.get("result", "")),
            "objective_status": obj_status,
            "verification": ver,
            "error": "" if ok else f"Objective verification status: {obj_status}",
        }

    async def _run_task(self, task: dict[str, Any]) -> None:
        tid = task["id"]
        fence = int(task.get("fencing_token", 0))
        cancel_tok = CancellationToken()
        self._cancel_tokens[tid] = cancel_tok
        hb_task = None

        async def _hb():
            while not cancel_tok.is_cancelled:
                await asyncio.sleep(20.0)
                if not self.queue.heartbeat(tid, self.worker_id, fencing_token=fence):
                    cancel_tok.cancel("Lost worker lease ownership")
                    return

        try:
            hb_task = asyncio.create_task(_hb())
            if self.task_executor is not None:
                res = await self.task_executor(task)
            else:
                res = await self._default_execute_task(task, cancel_tok)

            if cancel_tok.is_cancelled:
                raise asyncio.CancelledError(cancel_tok.reason)

            ok = bool(res.get("ok", True))
            output = str(res.get("result", ""))
            if ok:
                if not self.queue.transition(tid, "VERIFYING", result=output, expected_owner=self.worker_id, expected_fencing_token=fence):
                    return  # fenced out
                if not self.queue.transition(tid, "COMPLETED", result=output, expected_owner=self.worker_id, expected_fencing_token=fence):
                    return
                if task.get("objective_id"):
                    obj_st = res.get("objective_status") or ObjectiveStatus.COMPLETED_VERIFIED.value
                    self.db.execute(
                        "UPDATE objectives SET status=?, result=?, completed_at=?, updated_at=? WHERE id=?",
                        (obj_st, output, time.time(), time.time(), task["objective_id"]),
                    )
                payload = json.loads(task.get("payload") or "{}")
                if payload.get("notify_on_complete", True):
                    self.notifications.notify(
                        f"Completed: {task['title'][:80]}",
                        output[:500] or "Task finished successfully.",
                        priority="normal",
                        source=task.get("kind", "daemon"),
                        objective_id=task.get("objective_id", ""),
                    )
                sched_id = payload.get("schedule_id")
                if sched_id:
                    self.db.execute("UPDATE schedules SET last_status='completed' WHERE id=?", (sched_id,))
            else:
                raise RuntimeError(res.get("error") or output or "Task verification failed")
        except asyncio.CancelledError:
            cur = self.queue.get_task(tid)
            if cur and cur["status"] not in TERMINAL_STATES:
                if cur["status"] != "CANCELLING":
                    try:
                        self.queue.transition(tid, "CANCELLING", error="Cancelled during execution.",
                                              expected_owner=self.worker_id, expected_fencing_token=fence)
                    except ValueError:
                        pass
                self.queue.transition(tid, "CANCELLED", error="Cancelled during execution.",
                                      expected_fencing_token=fence)
            raise
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self.logger.warning("Task %s failed: %s", tid, err)
            fresh = self.queue.get_task(tid)
            if not fresh or int(fresh.get("fencing_token", 0)) != fence:
                return  # Fenced out by another worker
            fclass = classify_failure(err)
            decision = RecoveryManager.decide(fclass, int(fresh["attempts"]), int(fresh["max_attempts"]))
            if decision["retry"]:
                self.db.execute(
                    "UPDATE tasks SET status='RETRYING', retry_after=?, error=?, lease_owner='', "
                    "lease_expires_at=0, updated_at=? WHERE id=? AND fencing_token=?",
                    (time.time() + float(decision["delay_seconds"]), f"[{fclass}] {err}", time.time(), tid, fence),
                )
            else:
                self.queue.transition(tid, "FAILED", error=f"[{fclass}] {err}", expected_fencing_token=fence)
                self.notifications.notify(
                    f"Failed: {task['title'][:80]}",
                    f"[{fclass}] {err[:450]}",
                    priority="high",
                    source="daemon",
                    objective_id=task.get("objective_id", ""),
                )
        finally:
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
            self._cancel_tokens.pop(tid, None)
            self._active_tasks.pop(tid, None)

    async def step_once(self) -> dict[str, int]:
        """Single runtime tick: recover expired leases, collect atomic schedules, poll events, claim tasks."""
        recovered = self.queue.recover_expired_leases()
        created_sched = self.scheduler.collect_and_enqueue_due()
        events_emitted = await self.events.poll_watches()

        for tid in [k for k, t in self._active_tasks.items() if t.done()]:
            self._active_tasks.pop(tid, None)

        cap = self.resources.recommended_concurrency()
        claimed = 0
        while len(self._active_tasks) < cap:
            nxt = self.queue.claim_next(self.worker_id)
            if nxt is None:
                break
            task_dict = dict(nxt)
            self._active_tasks[task_dict["id"]] = asyncio.create_task(self._run_task(task_dict))
            claimed += 1

        if getattr(self.ctx, "browser", None) is not None:
            try:
                await self.ctx.browser.close_if_idle()
            except Exception:
                pass
        self.resources.run_periodic_maintenance()
        self._write_status()
        return {
            "recovered": len(recovered),
            "scheduled": len(created_sched),
            "events": events_emitted,
            "claimed": claimed,
        }

    def boot_recover(self) -> dict[str, Any]:
        reconciled = self.queue.reconcile_incomplete_executions(workspace=Path(self.config.PROJECT_ROOT))
        recovered_tasks = self.queue.recover_expired_leases()
        if getattr(self.ctx, "terminal", None) is not None:
            self.ctx.terminal.reconcile_jobs()
        self.recovered_on_boot = {
            "recovered_tasks": recovered_tasks,
            "reconciled_executions": len(reconciled),
        }
        return self.recovered_on_boot

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run_forever(self, tick_seconds: float = 1.0) -> None:
        self.acquire_single_instance()
        self.started_at = time.time()
        self.boot_recover()
        self._write_status()
        self.logger.info("JARVIS daemon started (%s, profile=%s)", self.worker_id, self.config.get("deployment_profile"))
        try:
            while not self._stop_event.is_set():
                await self.step_once()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=tick_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            for tid in list(self._active_tasks):
                await self.cancel_task(tid, timeout=2.0)
            self._active_tasks.clear()
            self._write_status({"stopped_at": time.time()})
            self.release_single_instance()
            self.logger.info("JARVIS daemon stopped cleanly.")
