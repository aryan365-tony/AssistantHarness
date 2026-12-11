"""Structured operational telemetry, LLM usage tracking, and system diagnostics."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class TelemetryManager:
    def __init__(self, db: Any, traces_dir: Path | str | None = None):
        self.db = db
        self.traces_dir = Path(traces_dir) if traces_dir else None
        if self.traces_dir:
            self.traces_dir.mkdir(parents=True, exist_ok=True)

    def record_event(self, kind: str, name: str, *, status: str = "ok",
                     duration_ms: float = 0.0, metadata: dict[str, Any] | None = None) -> None:
        now = time.time()
        self.db.execute(
            "INSERT INTO telemetry_events(kind, name, status, duration_ms, metadata, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (kind, name, status, float(duration_ms), json.dumps(metadata or {}), now),
        )
        if self.traces_dir:
            try:
                day_file = self.traces_dir / f"trace-{time.strftime('%Y-%m-%d')}.jsonl"
                with open(day_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "ts": now, "kind": kind, "name": name, "status": status,
                        "duration_ms": round(duration_ms, 2), "metadata": metadata or {},
                    }) + "\n")
            except OSError:
                pass

    def record_tool(self, name: str, agent: str, status: str, duration_ms: float) -> None:
        self.record_event("tool", name, status=status, duration_ms=duration_ms, metadata={"agent": agent})

    def record_llm(self, *, role: str, model: str, prompt_tokens: int, completion_tokens: int,
                   cached_tokens: int, total_tokens: int, latency_ms: float, status: str = "ok") -> None:
        self.db.execute(
            "INSERT INTO llm_usage(role, model, prompt_tokens, completion_tokens, cached_tokens, "
            "total_tokens, latency_ms, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (role, model, prompt_tokens, completion_tokens, cached_tokens, total_tokens,
             float(latency_ms), status, time.time()),
        )

    def summary(self, hours: float = 24.0) -> dict[str, Any]:
        since = time.time() - (hours * 3600.0)
        llm_row = self.db.query_one(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, "
            "COALESCE(SUM(completion_tokens),0) AS completion_tokens, "
            "COALESCE(SUM(cached_tokens),0) AS cached_tokens, "
            "COALESCE(SUM(total_tokens),0) AS total_tokens, "
            "COALESCE(AVG(latency_ms),0) AS avg_latency_ms, "
            "SUM(CASE WHEN status!='ok' THEN 1 ELSE 0 END) AS errors "
            "FROM llm_usage WHERE created_at >= ?",
            (since,),
        ) or {}
        tool_rows = self.db.query(
            "SELECT name, COUNT(*) AS calls, "
            "SUM(CASE WHEN status!='ok' THEN 1 ELSE 0 END) AS errors, "
            "ROUND(AVG(duration_ms), 2) AS avg_ms "
            "FROM telemetry_events WHERE kind='tool' AND created_at >= ? "
            "GROUP BY name ORDER BY calls DESC LIMIT 25",
            (since,),
        )
        task_counts = {
            r["status"]: r["cnt"]
            for r in self.db.query("SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status")
        }
        return {
            "window_hours": hours,
            "llm": llm_row,
            "tools": tool_rows,
            "tasks_by_status": task_counts,
        }

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM telemetry_events ORDER BY created_at DESC LIMIT ?", (limit,))
