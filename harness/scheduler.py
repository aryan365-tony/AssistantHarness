"""Durable, transactionally atomic timezone-aware scheduler."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field


def _resolve_tz(tz_name: str | None) -> dt.tzinfo:
    if not tz_name or tz_name.lower() == "local":
        return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    if tz_name.upper() == "UTC":
        return dt.timezone.utc
    return ZoneInfo(tz_name)


def _parse_cron_field(expr: str, lo: int, hi: int) -> set[int]:
    vals: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            step = max(1, int(step_s))
        if part == "*":
            vals.update(range(lo, hi + 1, step))
        elif "-" in part:
            a, b = part.split("-", 1)
            vals.update(range(max(lo, int(a)), min(hi, int(b)) + 1, step))
        else:
            v = int(part)
            if lo <= v <= hi:
                vals.add(v)
    if not vals:
        raise ValueError(f"Invalid cron field '{expr}' for range {lo}-{hi}")
    return vals


def next_cron_timestamp(cron_expr: str, after_ts: float, tz_name: str = "UTC") -> float:
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError("Cron expression must have 5 fields: minute hour day month weekday")
    mins = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    raw_dows = _parse_cron_field(parts[4], 0, 7)
    dows = {(d - 1) % 7 if d != 0 and d != 7 else 6 for d in raw_dows}

    tz = _resolve_tz(tz_name)
    cur = dt.datetime.fromtimestamp(after_ts, tz=tz).replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    limit = cur + dt.timedelta(days=366)
    while cur <= limit:
        if cur.month not in months:
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        if cur.day not in doms or cur.weekday() not in dows:
            cur = (cur + dt.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + dt.timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute not in mins:
            cur += dt.timedelta(minutes=1)
            continue
        return cur.timestamp()
    raise ValueError(f"Cron expression did not match within 1 year: {cron_expr}")


def compute_next_run(kind: str, spec: str, after_ts: float, timezone: str = "UTC") -> float | None:
    kind = kind.lower()
    if kind == "once":
        try:
            ts = float(spec)
        except ValueError:
            parsed = dt.datetime.fromisoformat(spec)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_resolve_tz(timezone))
            ts = parsed.timestamp()
        return ts if ts > after_ts else None
    if kind == "interval":
        sec = max(1.0, float(spec))
        return after_ts + sec
    if kind == "cron":
        return next_cron_timestamp(spec, after_ts, timezone)
    if kind == "condition":
        return after_ts + 5.0
    raise ValueError(f"Unsupported schedule kind: {kind}")


class Scheduler:
    """SQLite-persisted scheduler with transactional outbox / occurrence deduplication."""

    def __init__(self, db: Any, default_timezone: str = "UTC"):
        self.db = db
        self.default_timezone = default_timezone

    def add(
        self,
        name: str,
        kind: str,
        spec: str,
        objective_prompt: str,
        *,
        timezone: str | None = None,
        missed_policy: str = "run_once",
        payload: dict[str, Any] | None = None,
        deadline_seconds: float | None = None,
        depends_on_schedule_id: str = "",
        next_run_at: float | None = None,
    ) -> dict[str, Any]:
        sid = f"sched-{uuid.uuid4().hex[:10]}"
        tz = timezone or self.default_timezone
        now = time.time()
        nxt = next_run_at if next_run_at is not None else compute_next_run(kind, spec, now, tz)
        self.db.execute(
            "INSERT INTO schedules(id, name, kind, spec, timezone, objective_prompt, payload, missed_policy, "
            "enabled, next_run_at, last_run_at, last_status, run_count, deadline_seconds, depends_on_schedule_id, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, '', 0, ?, ?, ?, ?)",
            (
                sid, name, kind, spec, tz, objective_prompt, json.dumps(payload or {}),
                missed_policy, nxt, deadline_seconds, depends_on_schedule_id, now, now,
            ),
        )
        return self.get(sid)  # type: ignore[return-value]

    def get(self, schedule_id: str) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM schedules WHERE id=?", (schedule_id,))

    def list(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        if enabled_only:
            return self.db.query("SELECT * FROM schedules WHERE enabled=1 ORDER BY next_run_at ASC")
        return self.db.query("SELECT * FROM schedules ORDER BY created_at DESC")

    def update(self, schedule_id: str, *, enabled: bool | None = None, spec: str | None = None,
               objective_prompt: str | None = None, missed_policy: str | None = None) -> dict[str, Any] | None:
        row = self.get(schedule_id)
        if row is None:
            return None
        new_spec = spec if spec is not None else row["spec"]
        new_enabled = (1 if enabled else 0) if enabled is not None else row["enabled"]
        new_prompt = objective_prompt if objective_prompt is not None else row["objective_prompt"]
        new_policy = missed_policy if missed_policy is not None else row["missed_policy"]
        nxt = row["next_run_at"]
        if spec is not None or (enabled and row["next_run_at"] is None):
            nxt = compute_next_run(row["kind"], new_spec, time.time(), row["timezone"])
        self.db.execute(
            "UPDATE schedules SET spec=?, enabled=?, objective_prompt=?, missed_policy=?, next_run_at=?, updated_at=? WHERE id=?",
            (new_spec, new_enabled, new_prompt, new_policy, nxt, time.time(), schedule_id),
        )
        return self.get(schedule_id)

    def cancel(self, schedule_id: str) -> bool:
        return self.db.execute("UPDATE schedules SET enabled=0, updated_at=? WHERE id=?", (time.time(), schedule_id)) > 0

    def delete(self, schedule_id: str) -> bool:
        return self.db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,)) > 0

    def _condition_met(self, spec: str) -> bool:
        try:
            cond = json.loads(spec)
        except ValueError:
            return False
        if "file_exists" in cond:
            return Path(cond["file_exists"]).exists()
        return False

    def collect_and_enqueue_due(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Atomically advance due schedules and insert durable tasks + occurrences in ONE transaction."""
        now = now if now is not None else time.time()
        created_tasks: list[dict[str, Any]] = []
        with self.db.session() as conn:
            due_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
                    "ORDER BY next_run_at ASC",
                    (now,),
                ).fetchall()
            ]
            for row in due_rows:
                dep_id = row.get("depends_on_schedule_id") or ""
                if dep_id:
                    dep = conn.execute("SELECT last_status FROM schedules WHERE id=?", (dep_id,)).fetchone()
                    if not dep or dep["last_status"] != "completed":
                        continue
                if row["kind"] == "condition" and not self._condition_met(row["spec"]):
                    nxt = compute_next_run("condition", row["spec"], now, row["timezone"])
                    conn.execute("UPDATE schedules SET next_run_at=?, updated_at=? WHERE id=?", (nxt, now, row["id"]))
                    continue

                scheduled_at = float(row["next_run_at"])
                is_overdue = (now - scheduled_at) > 60.0
                if is_overdue and row["missed_policy"] == "skip" and row["kind"] != "once":
                    nxt = compute_next_run(row["kind"], row["spec"], now, row["timezone"])
                    conn.execute(
                        "UPDATE schedules SET next_run_at=?, last_status='skipped_missed', updated_at=? WHERE id=?",
                        (nxt, now, row["id"]),
                    )
                    continue

                missed_runs = 1
                if is_overdue and row["missed_policy"] == "catch_up" and row["kind"] == "interval":
                    sec = max(1.0, float(row["spec"]))
                    missed_runs = min(5, max(1, int((now - scheduled_at) // sec) + 1))

                base_payload = json.loads(row.get("payload") or "{}")
                for occ_idx in range(missed_runs):
                    occ_id = f"{int(scheduled_at * 1000)}:{occ_idx}"
                    tid = f"task-{uuid.uuid4().hex[:10]}"
                    try:
                        conn.execute(
                            "INSERT INTO schedule_occurrences(schedule_id, occurrence_id, task_id, scheduled_for, created_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (row["id"], occ_id, tid, scheduled_at, now),
                        )
                    except sqlite3.IntegrityError:
                        # Duplicate occurrence already materialized
                        continue
                    t_payload = {
                        **base_payload,
                        "prompt": row["objective_prompt"],
                        "schedule_id": row["id"],
                        "occurrence_id": occ_id,
                        "notify_on_complete": base_payload.get("notify_on_complete", True),
                    }
                    deadline = (now + float(row["deadline_seconds"])) if row.get("deadline_seconds") else None
                    conn.execute(
                        "INSERT INTO tasks(id, objective_id, parent_task_id, title, payload, status, priority, kind, "
                        "target_device, attempts, max_attempts, retry_after, deadline, dedupe_key, created_at, updated_at) "
                        "VALUES (?, '', '', ?, ?, 'QUEUED', 6, 'schedule', 'local', 0, 3, 0, ?, ?, ?, ?)",
                        (
                            tid,
                            f"[Scheduled] {row['name']}",
                            json.dumps(t_payload),
                            deadline,
                            f"sched:{row['id']}:{occ_id}",
                            now,
                            now,
                        ),
                    )
                    created_tasks.append({"id": tid, "schedule_id": row["id"], "occurrence_id": occ_id, "name": row["name"]})

                if row["kind"] == "once":
                    conn.execute(
                        "UPDATE schedules SET enabled=0, next_run_at=NULL, last_run_at=?, run_count=run_count+?, "
                        "last_status='dispatched', updated_at=? WHERE id=?",
                        (now, missed_runs, now, row["id"]),
                    )
                else:
                    nxt = compute_next_run(row["kind"], row["spec"], now, row["timezone"])
                    conn.execute(
                        "UPDATE schedules SET next_run_at=?, last_run_at=?, run_count=run_count+?, "
                        "last_status='dispatched', updated_at=? WHERE id=?",
                        (nxt, now, missed_runs, now, row["id"]),
                    )
        return created_tasks

    def collect_due(self, now: float | None = None) -> list[dict[str, Any]]:
        """Legacy helper preserved for direct unit inspection; daemon uses atomic collect_and_enqueue_due()."""
        now = now if now is not None else time.time()
        due_rows = self.db.query(
            "SELECT * FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "ORDER BY next_run_at ASC",
            (now,),
        )
        dispatched: list[dict[str, Any]] = []
        for row in due_rows:
            dep_id = row.get("depends_on_schedule_id") or ""
            if dep_id:
                dep = self.get(dep_id)
                if not dep or dep.get("last_status") != "completed":
                    continue
            if row["kind"] == "condition" and not self._condition_met(row["spec"]):
                nxt = compute_next_run("condition", row["spec"], now, row["timezone"])
                self.db.execute("UPDATE schedules SET next_run_at=?, updated_at=? WHERE id=?", (nxt, now, row["id"]))
                continue

            missed_runs = 1
            scheduled_at = float(row["next_run_at"])
            is_overdue = (now - scheduled_at) > 60.0
            if is_overdue and row["missed_policy"] == "skip" and row["kind"] != "once":
                nxt = compute_next_run(row["kind"], row["spec"], now, row["timezone"])
                self.db.execute(
                    "UPDATE schedules SET next_run_at=?, last_status='skipped_missed', updated_at=? WHERE id=?",
                    (nxt, now, row["id"]),
                )
                continue
            if is_overdue and row["missed_policy"] == "catch_up" and row["kind"] == "interval":
                sec = max(1.0, float(row["spec"]))
                missed_runs = min(5, max(1, int((now - scheduled_at) // sec) + 1))

            for _ in range(missed_runs):
                dispatched.append(dict(row))

            if row["kind"] == "once":
                self.db.execute(
                    "UPDATE schedules SET enabled=0, next_run_at=NULL, last_run_at=?, run_count=run_count+?, "
                    "last_status='dispatched', updated_at=? WHERE id=?",
                    (now, missed_runs, now, row["id"]),
                )
            else:
                nxt = compute_next_run(row["kind"], row["spec"], now, row["timezone"])
                self.db.execute(
                    "UPDATE schedules SET next_run_at=?, last_run_at=?, run_count=run_count+?, "
                    "last_status='dispatched', updated_at=? WHERE id=?",
                    (nxt, now, missed_runs, now, row["id"]),
                )
        return dispatched


class CreateScheduleArgs(BaseModel):
    name: str
    kind: str = Field(description="once, interval (seconds), cron (5-field), or condition (JSON).")
    spec: str = Field(description="ISO timestamp/epoch for once, seconds for interval, '0 8 * * *' for cron.")
    objective_prompt: str = Field(description="Objective instruction to execute when triggered.")
    timezone: str = Field(default="local")
    missed_policy: str = Field(default="run_once", description="run_once, skip, or catch_up.")


class ManageScheduleArgs(BaseModel):
    schedule_id: str
    enabled: bool | None = None
    spec: str | None = None
    objective_prompt: str | None = None


def make_scheduler_tools(ctx) -> list[StructuredTool]:
    sched = Scheduler(ctx.db, default_timezone=ctx.config.get("timezone", "local"))
    ctx.scheduler = sched

    def schedule_create(name: str, kind: str, spec: str, objective_prompt: str,
                        timezone: str = "local", missed_policy: str = "run_once") -> str:
        rec = sched.add(name, kind, spec, objective_prompt, timezone=timezone, missed_policy=missed_policy)
        return json.dumps(rec, indent=2)

    def schedule_list() -> str:
        return json.dumps({"schedules": sched.list()}, indent=2)

    def schedule_update(schedule_id: str, enabled: bool | None = None, spec: str | None = None,
                        objective_prompt: str | None = None) -> str:
        rec = sched.update(schedule_id, enabled=enabled, spec=spec, objective_prompt=objective_prompt)
        return json.dumps(rec, indent=2) if rec else f"Error: schedule '{schedule_id}' not found."

    def schedule_cancel(schedule_id: str) -> str:
        ok = sched.cancel(schedule_id)
        return json.dumps({"cancelled": ok, "schedule_id": schedule_id})

    return [
        StructuredTool.from_function(func=schedule_create, name="schedule_create",
            description="Create a persistent one-time, interval, cron, or conditional scheduled objective.",
            args_schema=CreateScheduleArgs),
        StructuredTool.from_function(func=schedule_list, name="schedule_list",
            description="List all persisted schedules."),
        StructuredTool.from_function(func=schedule_update, name="schedule_update",
            description="Modify or pause/resume an existing schedule.", args_schema=ManageScheduleArgs),
        StructuredTool.from_function(func=schedule_cancel, name="schedule_cancel",
            description="Disable/cancel a schedule by ID."),
    ]
