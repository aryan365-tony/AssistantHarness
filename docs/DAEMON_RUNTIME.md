# Persistent 24/7 Daemon & Durable Task Engine

Implemented in `harness/daemon.py`, `harness/db.py`, and `harness/resources.py`.

## Task State Machine

Every queued unit of work transitions through explicit persisted states in SQLite `tasks`:

`CREATED` → `QUEUED` → `PLANNING` → `RUNNING` → `VERIFYING` → `COMPLETED`
With recovery & control transitions: `WAITING`, `RETRYING`, `PAUSED`, `FAILED`, `CANCELLED`.

## Reliability Mechanisms

- **Single-instance coordination**: PID lockfile in `.harness/daemon/daemon.pid`.
- **Leases & heartbeats**: Claiming a task sets `lease_owner`, `lease_expires_at`, and `heartbeat_at` (renewed every 20s while running).
- **Crash recovery (`boot_recover()`)**:
  - `recover_expired_leases()` transitions stale `RUNNING` tasks back to `RETRYING` (or `FAILED` once `attempts >= max_attempts`).
  - `reconcile_incomplete_executions()` marks unfinished `execution_records` (`status='started'`) as `unknown` and `reconciled=1` rather than silently replaying side effects.
  - `TerminalManager.reconcile_jobs()` verifies persisted `background_jobs` PIDs against `/proc` and marks dead jobs as `exited_unknown`.
- **Dependencies & deduplication**: `task_dependencies` blocks downstream tasks until upstream tasks reach `COMPLETED`, and `propagate_dependency_failures()` fails downstream tasks when an upstream dependency fails or is cancelled. `dedupe_key` prevents duplicate active tasks.
- **Resource throttling**: `ResourceManager.recommended_concurrency()` scales down to 1 worker when available RAM < 350 MiB, RAM usage > 88%, thermal zone >= 80°C, or CPU > 85%.
