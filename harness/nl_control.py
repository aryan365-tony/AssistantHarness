"""Natural-language runtime operational control tool."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from .backup import create_backup
from .daemon import JarvisDaemon, TaskQueue
from .events import EventSubscriptionManager
from .resources import ResourceManager
from .scheduler import Scheduler


class RuntimeControlArgs(BaseModel):
    action: str = Field(
        description=(
            "One of: status, active_tasks, cancel_task, pause_task, resume_task, retry_task, "
            "why_failed, list_schedules, list_watches, health, backup."
        )
    )
    task_id: str | None = Field(default=None, description="Task ID for cancel/pause/resume/retry/why_failed.")
    backup_dir: str | None = Field(default=None, description="Target directory for backup.")


def make_runtime_control_tool(ctx) -> StructuredTool:
    async def runtime_control(action: str, task_id: str | None = None, backup_dir: str | None = None) -> str:
        act = (action or "").lower()
        q = TaskQueue(ctx.db)
        sched = Scheduler(ctx.db, default_timezone=ctx.config.get("timezone", "local"))
        res = ctx.resources or ResourceManager(ctx.config, ctx.db)

        if act == "status":
            return json.dumps({
                "daemon": JarvisDaemon.read_status(ctx.config.DAEMON_DIR),
                "resources": res.snapshot(),
                "active_tasks": q.list_tasks(status="RUNNING", limit=10),
                "queued_tasks": q.list_tasks(status="QUEUED", limit=10),
                "llm": ctx.llm.health_metrics() if hasattr(ctx.llm, "health_metrics") else {},
            }, indent=2)
        if act == "active_tasks":
            running = q.list_tasks(status="RUNNING", limit=20)
            queued = q.list_tasks(status="QUEUED", limit=20)
            retrying = q.list_tasks(status="RETRYING", limit=20)
            return json.dumps({"running": running, "queued": queued, "retrying": retrying}, indent=2)
        if act == "cancel_task":
            if not task_id:
                active = q.list_tasks(status="RUNNING", limit=1) or q.list_tasks(status="QUEUED", limit=1)
                task_id = active[0]["id"] if active else ""
            if not task_id:
                return json.dumps({"ok": False, "error": "No active or queued task found to cancel."})
            daemon = getattr(ctx, "daemon", None)
            if daemon is not None:
                ok = await daemon.cancel_task(task_id)
            else:
                ok = q.cancel(task_id)
            return json.dumps({"ok": ok, "task_id": task_id, "task": q.get_task(task_id)}, indent=2)
        if act == "pause_task":
            if not task_id:
                return json.dumps({"ok": False, "error": "task_id is required"})
            return json.dumps({"ok": q.pause(task_id), "task_id": task_id})
        if act == "resume_task":
            if not task_id:
                return json.dumps({"ok": False, "error": "task_id is required"})
            return json.dumps({"ok": q.resume(task_id), "task_id": task_id})
        if act == "retry_task":
            if not task_id:
                failed = q.list_tasks(status="FAILED", limit=1)
                task_id = failed[0]["id"] if failed else ""
            if not task_id:
                return json.dumps({"ok": False, "error": "No failed task found to retry."})
            return json.dumps({"ok": q.retry(task_id), "task_id": task_id})
        if act == "why_failed":
            t = q.get_task(task_id) if task_id else (q.list_tasks(status="FAILED", limit=1) or [None])[0]
            if not t:
                return json.dumps({"ok": False, "error": "No failed task found."})
            execs = ctx.db.query(
                "SELECT execution_id, tool_name, status, error, error_type, exit_code, duration_ms "
                "FROM execution_records WHERE task_id=? ORDER BY started_at DESC LIMIT 10",
                (t["id"],),
            )
            return json.dumps({"task": t, "execution_records": execs}, indent=2)
        if act == "list_schedules":
            return json.dumps({"schedules": sched.list()}, indent=2)
        if act == "list_watches":
            subs = EventSubscriptionManager(ctx.db).list()
            return json.dumps({"subscriptions": subs}, indent=2)
        if act == "health":
            llm_h = await ctx.llm.health_check() if hasattr(ctx.llm, "health_check") else {}
            return json.dumps({"llm_endpoint": llm_h, "resources": res.snapshot()}, indent=2)
        if act == "backup":
            dest = Path(backup_dir) if backup_dir else (Path(ctx.config.CHECKPOINT_DB).parent / "backups" / "latest")
            return json.dumps(create_backup(ctx.config, dest), indent=2)
        return json.dumps({"error": f"Unknown runtime_control action: {action}"})

    return StructuredTool.from_function(
        coroutine=runtime_control,
        name="runtime_control",
        description=(
            "Inspect or control JARVIS runtime state (active tasks, cancel/pause/resume/retry tasks, "
            "diagnose failed tasks, inspect RAM/CPU/endpoint health, list schedules/watches, create backup)."
        ),
        args_schema=RuntimeControlArgs,
    )
