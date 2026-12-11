"""Unified SQLite persistence and schema migrations for the JARVIS runtime."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

LATEST_SCHEMA_VERSION = 2

MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER PRIMARY KEY,
        applied_at REAL NOT NULL
    );

    -- Persistent personal/project/task memory
    CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY,
        category TEXT NOT NULL,           -- working | episodic | semantic | procedural | prospective | environmental
        scope TEXT NOT NULL DEFAULT 'global', -- global | project | task
        project_id TEXT DEFAULT '',
        task_id TEXT DEFAULT '',
        content TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'observed', -- user_stated | inferred | observed
        confidence REAL NOT NULL DEFAULT 0.8,
        importance REAL NOT NULL DEFAULT 0.5,
        entities TEXT NOT NULL DEFAULT '[]',     -- JSON list of strings
        evidence TEXT NOT NULL DEFAULT '',
        valid_from REAL NOT NULL,
        valid_until REAL,
        superseded_by TEXT,
        embedding TEXT,                          -- optional JSON float list
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_retrieved_at REAL,
        access_count INTEGER NOT NULL DEFAULT 0,
        deleted INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_memories_cat_scope ON memories(category, scope, deleted);
    CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project_id, deleted);
    CREATE INDEX IF NOT EXISTS idx_memories_updated ON memories(updated_at DESC);

    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
        id UNINDEXED,
        content,
        entities,
        category UNINDEXED,
        project_id UNINDEXED,
        tokenize='porter unicode61'
    );

    -- Objectives & durable tasks
    CREATE TABLE IF NOT EXISTS objectives (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'cli',
        status TEXT NOT NULL DEFAULT 'CREATED',
        priority INTEGER NOT NULL DEFAULT 5,
        thread_id TEXT DEFAULT '',
        project_root TEXT DEFAULT '',
        metadata TEXT NOT NULL DEFAULT '{}',
        result TEXT DEFAULT '',
        error TEXT DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    );

    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        objective_id TEXT DEFAULT '',
        parent_task_id TEXT DEFAULT '',
        title TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'CREATED',
        priority INTEGER NOT NULL DEFAULT 5,
        kind TEXT NOT NULL DEFAULT 'agent',      -- agent | shell | schedule | desktop | verification | custom
        target_device TEXT NOT NULL DEFAULT 'local',
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        retry_after REAL NOT NULL DEFAULT 0,
        deadline REAL,
        lease_owner TEXT DEFAULT '',
        lease_expires_at REAL DEFAULT 0,
        heartbeat_at REAL DEFAULT 0,
        dedupe_key TEXT DEFAULT '',
        checkpoint TEXT NOT NULL DEFAULT '{}',
        result TEXT DEFAULT '',
        error TEXT DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, priority DESC, created_at ASC);
    CREATE INDEX IF NOT EXISTS idx_tasks_dedupe ON tasks(dedupe_key);

    CREATE TABLE IF NOT EXISTS task_dependencies (
        task_id TEXT NOT NULL,
        depends_on_task_id TEXT NOT NULL,
        PRIMARY KEY (task_id, depends_on_task_id)
    );

    -- Idempotency / tool execution reconciliation log
    CREATE TABLE IF NOT EXISTS execution_records (
        execution_id TEXT PRIMARY KEY,
        task_id TEXT DEFAULT '',
        tool_name TEXT NOT NULL,
        args_hash TEXT NOT NULL,
        status TEXT NOT NULL,                    -- started | completed | failed | unknown
        output TEXT DEFAULT '',
        error TEXT DEFAULT '',
        reconciled INTEGER NOT NULL DEFAULT 0,
        started_at REAL NOT NULL,
        finished_at REAL
    );
    CREATE INDEX IF NOT EXISTS idx_exec_task ON execution_records(task_id, started_at DESC);

    -- Durable schedules
    CREATE TABLE IF NOT EXISTS schedules (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,                      -- once | interval | cron | condition
        spec TEXT NOT NULL,                      -- ISO timestamp | seconds | 5-field cron | condition JSON
        timezone TEXT NOT NULL DEFAULT 'UTC',
        objective_prompt TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        missed_policy TEXT NOT NULL DEFAULT 'run_once', -- run_once | skip | catch_up
        enabled INTEGER NOT NULL DEFAULT 1,
        next_run_at REAL,
        last_run_at REAL,
        last_status TEXT DEFAULT '',
        run_count INTEGER NOT NULL DEFAULT 0,
        deadline_seconds REAL,
        depends_on_schedule_id TEXT DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, next_run_at);

    -- Events & proactive notifications
    CREATE TABLE IF NOT EXISTS events_log (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        event_type TEXT NOT NULL,
        dedupe_key TEXT DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}',
        handled INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_events_created ON events_log(created_at DESC);

    CREATE TABLE IF NOT EXISTS notifications (
        id TEXT PRIMARY KEY,
        priority TEXT NOT NULL DEFAULT 'normal', -- low | normal | high | urgent
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'runtime',
        objective_id TEXT DEFAULT '',
        read INTEGER NOT NULL DEFAULT 0,
        delivered INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_notif_read ON notifications(read, created_at DESC);

    -- Background terminal jobs
    CREATE TABLE IF NOT EXISTS background_jobs (
        id TEXT PRIMARY KEY,
        command TEXT NOT NULL,
        cwd TEXT NOT NULL,
        pid INTEGER,
        pgid INTEGER,
        status TEXT NOT NULL DEFAULT 'running',  -- running | exited | killed | orphaned | unknown
        exit_code INTEGER,
        log_path TEXT DEFAULT '',
        started_at REAL NOT NULL,
        finished_at REAL
    );

    -- Skills metrics & tool version metadata
    CREATE TABLE IF NOT EXISTS skills_metrics (
        skill_name TEXT PRIMARY KEY,
        version INTEGER NOT NULL DEFAULT 1,
        executions INTEGER NOT NULL DEFAULT 0,
        successes INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0,
        total_duration REAL NOT NULL DEFAULT 0.0,
        last_success_at REAL,
        last_failure_at REAL,
        environment TEXT DEFAULT '',
        failure_patterns TEXT NOT NULL DEFAULT '[]',
        candidate_notes TEXT DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS tool_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tool_name TEXT NOT NULL,
        version INTEGER NOT NULL,
        file_path TEXT NOT NULL,
        backup_path TEXT DEFAULT '',
        checksum TEXT NOT NULL,
        metadata TEXT NOT NULL DEFAULT '{}',
        tests_passed INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_tool_versions_name ON tool_versions(tool_name, version DESC);

    -- Telemetry & LLM usage
    CREATE TABLE IF NOT EXISTS telemetry_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ok',
        duration_ms REAL DEFAULT 0,
        metadata TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_telemetry_kind ON telemetry_events(kind, created_at DESC);

    CREATE TABLE IF NOT EXISTS llm_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        role TEXT NOT NULL DEFAULT 'orchestrator',
        model TEXT NOT NULL,
        prompt_tokens INTEGER DEFAULT 0,
        completion_tokens INTEGER DEFAULT 0,
        cached_tokens INTEGER DEFAULT 0,
        total_tokens INTEGER DEFAULT 0,
        latency_ms REAL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'ok',
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at DESC);

    -- Remote execution nodes
    CREATE TABLE IF NOT EXISTS devices (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        platform TEXT NOT NULL DEFAULT 'linux',
        transport TEXT NOT NULL DEFAULT 'http', -- http | ssh | local
        endpoint TEXT NOT NULL,
        capabilities TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'unknown',
        last_seen_at REAL,
        metadata TEXT NOT NULL DEFAULT '{}'
    );

    -- Conversation index across interfaces
    CREATE TABLE IF NOT EXISTS conversations (
        thread_id TEXT PRIMARY KEY,
        title TEXT DEFAULT '',
        source TEXT NOT NULL DEFAULT 'cli',
        project_root TEXT DEFAULT '',
        last_message TEXT DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    2: """
    -- v0.3 migration: fencing tokens, atomic schedule occurrences, event subscriptions, rich execution envelopes
    ALTER TABLE tasks ADD COLUMN fencing_token INTEGER NOT NULL DEFAULT 0;

    CREATE TABLE IF NOT EXISTS schedule_occurrences (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        schedule_id TEXT NOT NULL,
        occurrence_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        scheduled_for REAL NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(schedule_id, occurrence_id)
    );

    CREATE TABLE IF NOT EXISTS event_subscriptions (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '*',
        event_type TEXT NOT NULL,
        filter_json TEXT NOT NULL DEFAULT '{}',
        objective_prompt TEXT NOT NULL,
        cooldown_seconds REAL NOT NULL DEFAULT 5.0,
        max_per_hour INTEGER NOT NULL DEFAULT 30,
        enabled INTEGER NOT NULL DEFAULT 1,
        last_triggered_at REAL DEFAULT 0,
        trigger_count INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    );

    ALTER TABLE execution_records ADD COLUMN tool_version TEXT DEFAULT '1.0.0';
    ALTER TABLE execution_records ADD COLUMN error_type TEXT DEFAULT '';
    ALTER TABLE execution_records ADD COLUMN exit_code INTEGER;
    ALTER TABLE execution_records ADD COLUMN repeatability TEXT DEFAULT 'unknown';
    ALTER TABLE execution_records ADD COLUMN intent_payload TEXT DEFAULT '{}';
    ALTER TABLE execution_records ADD COLUMN artifacts TEXT DEFAULT '[]';
    ALTER TABLE execution_records ADD COLUMN duration_ms REAL DEFAULT 0;
    ALTER TABLE execution_records ADD COLUMN fencing_token INTEGER DEFAULT 0;

    ALTER TABLE objectives ADD COLUMN criteria_json TEXT DEFAULT '[]';
    ALTER TABLE objectives ADD COLUMN retry_budget INTEGER DEFAULT 3;
    ALTER TABLE objectives ADD COLUMN execution_budget INTEGER DEFAULT 80;
    ALTER TABLE objectives ADD COLUMN progress_json TEXT DEFAULT '{}';
    ALTER TABLE objectives ADD COLUMN trigger_source TEXT DEFAULT 'user';
    """,
}


class RuntimeDB:
    """Thread-safe SQLite database manager with WAL mode and schema migrations."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.migrate()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
        return self._conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            cur = conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self.session() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount

    def migrate(self) -> int:
        with self._lock:
            conn = self._connect()
            current = 0
            has_table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
            ).fetchone()
            if has_table:
                row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
                current = int(row["v"] or 0) if row else 0
            for ver in sorted(MIGRATIONS):
                if ver > current:
                    conn.executescript(MIGRATIONS[ver])
                    conn.execute(
                        "INSERT OR REPLACE INTO schema_version(version, applied_at) VALUES (?, ?)",
                        (ver, time.time()),
                    )
                    conn.commit()
                    current = ver
            return current

    def maintain(self) -> dict[str, Any]:
        """Run lightweight SQLite maintenance suitable for Raspberry Pi."""
        with self._lock:
            conn = self._connect()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA optimize")
            size = self.db_path.stat().st_size if self.db_path.exists() else 0
            return {"db_path": str(self.db_path), "size_bytes": size}

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
