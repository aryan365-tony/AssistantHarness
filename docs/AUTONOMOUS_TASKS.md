# Autonomous Tasks, Scheduling & Events

## Durable Scheduler (`harness/scheduler.py`)

Persisted in the SQLite `schedules` table so schedules survive reboots and daemon restarts.

Supported schedule types:
- `once`: ISO-8601 timestamp or Unix epoch seconds.
- `interval`: recurring every N seconds.
- `cron`: standard 5-field cron expression (`minute hour day month weekday`) evaluated with `zoneinfo` timezone support.
- `condition`: conditional trigger (e.g., `{"file_exists": "/path/to/flag"}`).

Missed-run policies when the daemon was offline past `next_run_at`:
- `run_once` (default): run once and advance to the next future slot.
- `skip`: skip overdue runs and advance to the next future slot.
- `catch_up`: catch up missed interval runs (capped at 5 per tick to avoid storms).

Tools available to the LLM: `schedule_create`, `schedule_list`, `schedule_update`, `schedule_cancel`.

## Event Bus & Proactive Notifications (`harness/events.py`)

- `EventBus`: async pub/sub with `dedupe_key` debouncing, directory/file watchers (`add_directory_watch`), webhook ingestion (`POST /api/webhook/{topic}`), and `events_log` audit records.
- `NotificationManager`: persistent prioritized notifications (`low`, `normal`, `high`, `urgent`) surfaced in CLI `/status`, `harness web` dashboard, and SSE stream `/api/events/stream`.

## Controlled Self-Improvement (`harness/self_improve.py`)

`SelfImprover.propose_and_test()` copies the repository to an isolated temporary staging directory, applies the candidate file update, runs `pytest tests -q`, and saves a rollback backup before `apply(upgrade_id)` is allowed.
