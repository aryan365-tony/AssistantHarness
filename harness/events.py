"""Event bus, durable event->objective subscriptions, debouncing, and prioritized notifications."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field


@dataclass
class Event:
    source: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str = ""
    id: str = field(default_factory=lambda: f"evt-{uuid.uuid4().hex[:10]}")
    created_at: float = field(default_factory=time.time)


class NotificationManager:
    """Persistent prioritized notifications with duplicate suppression across CLI and web UI."""

    def __init__(self, db: Any):
        self.db = db
        self._subscribers: list[asyncio.Queue] = []

    def notify(self, title: str, body: str, *, priority: str = "normal",
               source: str = "runtime", objective_id: str = "", dedupe_seconds: float = 300.0) -> dict[str, Any]:
        now = time.time()
        if priority != "urgent" and dedupe_seconds > 0:
            existing = self.db.query_one(
                "SELECT * FROM notifications WHERE title=? AND source=? AND read=0 AND created_at > ? "
                "ORDER BY created_at DESC LIMIT 1",
                (title[:200], source, now - dedupe_seconds),
            )
            if existing is not None:
                return existing

        nid = f"notif-{uuid.uuid4().hex[:10]}"
        self.db.execute(
            "INSERT INTO notifications(id, priority, title, body, source, objective_id, read, delivered, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?)",
            (nid, priority, title[:200], body[:2000], source, objective_id, now),
        )
        item = {
            "id": nid, "priority": priority, "title": title, "body": body,
            "source": source, "objective_id": objective_id, "created_at": now, "read": 0,
        }
        for q in list(self._subscribers):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass
        return item

    def list(self, *, unread_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        if unread_only:
            return self.db.query(
                "SELECT * FROM notifications WHERE read=0 ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        return self.db.query("SELECT * FROM notifications ORDER BY created_at DESC LIMIT ?", (limit,))

    def mark_read(self, notification_id: str | None = None) -> int:
        if notification_id:
            return self.db.execute("UPDATE notifications SET read=1 WHERE id=?", (notification_id,))
        return self.db.execute("UPDATE notifications SET read=1 WHERE read=0")

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subscribers:
            self._subscribers.remove(q)


class EventSubscriptionManager:
    """Durable event->objective/task triggers with cooldowns, rate limiting, and anti-recursion."""

    def __init__(self, db: Any):
        self.db = db

    def add(
        self,
        name: str,
        event_type: str,
        objective_prompt: str,
        *,
        source: str = "*",
        filter_spec: dict[str, Any] | None = None,
        cooldown_seconds: float = 5.0,
        max_per_hour: int = 30,
    ) -> dict[str, Any]:
        sub_id = f"esub-{uuid.uuid4().hex[:10]}"
        now = time.time()
        self.db.execute(
            "INSERT INTO event_subscriptions(id, name, source, event_type, filter_json, objective_prompt, "
            "cooldown_seconds, max_per_hour, enabled, last_triggered_at, trigger_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?)",
            (sub_id, name, source, event_type, json.dumps(filter_spec or {}), objective_prompt,
             float(cooldown_seconds), int(max_per_hour), now),
        )
        return self.db.query_one("SELECT * FROM event_subscriptions WHERE id=?", (sub_id,))  # type: ignore[return-value]

    def list(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        if enabled_only:
            return self.db.query("SELECT * FROM event_subscriptions WHERE enabled=1 ORDER BY created_at DESC")
        return self.db.query("SELECT * FROM event_subscriptions ORDER BY created_at DESC")

    def disable(self, sub_id: str) -> bool:
        return self.db.execute("UPDATE event_subscriptions SET enabled=0 WHERE id=?", (sub_id,)) > 0

    @staticmethod
    def _matches_filter(sub: dict[str, Any], evt: Event) -> bool:
        if sub["source"] not in {"*", evt.source}:
            return False
        if sub["event_type"] not in {"*", evt.event_type}:
            return False
        flt = json.loads(sub.get("filter_json") or "{}")
        for k, v in flt.items():
            if k == "path_contains":
                files = evt.payload.get("added", []) + evt.payload.get("modified", [])
                if not any(str(v) in str(f) for f in files):
                    return False
            elif evt.payload.get(k) != v:
                return False
        return True

    def dispatch_event_to_tasks(self, evt: Event) -> list[str]:
        """Match event against persisted subscriptions and atomically create objective + queued task."""
        # Guard against recursive trigger loops from event-originated tasks
        if evt.payload.get("_event_depth", 0) >= 2:
            return []
        now = time.time()
        subs = self.list(enabled_only=True)
        created_task_ids: list[str] = []

        for sub in subs:
            if not self._matches_filter(sub, evt):
                continue
            last_t = float(sub.get("last_triggered_at") or 0.0)
            if (now - last_t) < float(sub.get("cooldown_seconds") or 0.0):
                continue
            # Check hourly storm limit
            hour_count = self.db.query_one(
                "SELECT COUNT(*) AS c FROM tasks WHERE kind='event' AND dedupe_key LIKE ? AND created_at > ?",
                (f"evt:{sub['id']}:%", now - 3600.0),
            )
            if hour_count and int(hour_count["c"]) >= int(sub.get("max_per_hour") or 30):
                continue

            rendered_prompt = (
                f"{sub['objective_prompt']}\n\n"
                f"Triggered by event {evt.event_type} from {evt.source}:\n"
                f"{json.dumps(evt.payload, ensure_ascii=False)}"
            )
            oid = f"obj-{uuid.uuid4().hex[:10]}"
            tid = f"task-{uuid.uuid4().hex[:10]}"
            dedupe = f"evt:{sub['id']}:{evt.id}"
            payload = {
                "prompt": rendered_prompt,
                "event_id": evt.id,
                "subscription_id": sub["id"],
                "notify_on_complete": True,
                "_event_depth": int(evt.payload.get("_event_depth", 0)) + 1,
            }
            with self.db.session() as conn:
                conn.execute(
                    "INSERT INTO objectives(id, title, description, source, status, priority, trigger_source, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'event', 'CREATED', 6, ?, ?, ?)",
                    (oid, f"[Event] {sub['name']}", rendered_prompt[:500], evt.event_type, now, now),
                )
                conn.execute(
                    "INSERT INTO tasks(id, objective_id, parent_task_id, title, payload, status, priority, kind, "
                    "target_device, attempts, max_attempts, retry_after, dedupe_key, created_at, updated_at) "
                    "VALUES (?, ?, '', ?, ?, 'QUEUED', 6, 'event', 'local', 0, 3, 0, ?, ?, ?)",
                    (tid, oid, f"[Event] {sub['name']}", json.dumps(payload), dedupe, now, now),
                )
                conn.execute(
                    "UPDATE event_subscriptions SET last_triggered_at=?, trigger_count=trigger_count+1 WHERE id=?",
                    (now, sub["id"]),
                )
                conn.execute("UPDATE events_log SET handled=1 WHERE id=?", (evt.id,))
            created_task_ids.append(tid)
        return created_task_ids


class EventBus:
    """Async event dispatcher with debouncing, deduplication, file watchers, and durable subscription routing."""

    def __init__(self, db: Any = None, debounce_seconds: float = 1.0):
        self.db = db
        self.debounce_seconds = debounce_seconds
        self._handlers: dict[str, list[Callable[[Event], Awaitable[None]]]] = {}
        self._recent_dedupe: dict[str, float] = {}
        self._watches: list[dict[str, Any]] = []
        self.subscriptions = EventSubscriptionManager(db) if db is not None else None

    def subscribe(self, event_type: str, handler: Callable[[Event], Awaitable[None]]) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    def add_directory_watch(self, path: Path | str, *, event_type: str = "file.changed",
                            pattern: str = "*", interval: float = 2.0) -> None:
        p = Path(path)
        snapshot = self._snapshot_dir(p, pattern) if p.exists() else {}
        self._watches.append({
            "path": p, "event_type": event_type, "pattern": pattern,
            "interval": interval, "last_check": 0.0, "snapshot": snapshot,
        })

    @staticmethod
    def _snapshot_dir(path: Path, pattern: str) -> dict[str, float]:
        out: dict[str, float] = {}
        if not path.exists():
            return out
        for item in path.glob(pattern):
            if item.is_file():
                try:
                    out[str(item)] = item.stat().st_mtime
                except OSError:
                    pass
        return out

    async def emit(self, source: str, event_type: str, payload: dict[str, Any] | None = None,
                   *, dedupe_key: str = "") -> bool:
        now = time.monotonic()
        if dedupe_key:
            last = self._recent_dedupe.get(dedupe_key)
            if last is not None and (now - last) < self.debounce_seconds:
                return False
            self._recent_dedupe[dedupe_key] = now
            if len(self._recent_dedupe) > 1000:
                cutoff = now - max(10.0, self.debounce_seconds * 5)
                self._recent_dedupe = {k: v for k, v in self._recent_dedupe.items() if v >= cutoff}

        evt = Event(source=source, event_type=event_type, payload=payload or {}, dedupe_key=dedupe_key)
        if self.db is not None:
            self.db.execute(
                "INSERT INTO events_log(id, source, event_type, dedupe_key, payload, handled, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?)",
                (evt.id, evt.source, evt.event_type, evt.dedupe_key, json.dumps(evt.payload), evt.created_at),
            )
            if self.subscriptions is not None:
                self.subscriptions.dispatch_event_to_tasks(evt)

        handlers = list(self._handlers.get(event_type, [])) + list(self._handlers.get("*", []))
        for h in handlers:
            try:
                await h(evt)
            except Exception:
                pass
        if self.db is not None and handlers:
            self.db.execute("UPDATE events_log SET handled=1 WHERE id=?", (evt.id,))
        return True

    async def poll_watches(self) -> int:
        emitted = 0
        now = time.monotonic()
        for w in self._watches:
            if (now - w["last_check"]) < w["interval"]:
                continue
            w["last_check"] = now
            cur = self._snapshot_dir(w["path"], w["pattern"])
            prev = w["snapshot"]
            added = sorted(set(cur) - set(prev))
            modified = sorted(k for k in set(cur) & set(prev) if cur[k] != prev[k])
            removed = sorted(set(prev) - set(cur))
            w["snapshot"] = cur
            if added or modified or removed:
                ok = await self.emit(
                    "watcher",
                    w["event_type"],
                    {"directory": str(w["path"]), "added": added, "modified": modified, "removed": removed},
                    dedupe_key=f"watch:{w['path']}:{','.join(added + modified + removed)}",
                )
                if ok:
                    emitted += 1
        return emitted


class NotifyArgs(BaseModel):
    title: str
    body: str
    priority: str = Field(default="normal", description="low, normal, high, or urgent.")


class EventWatchArgs(BaseModel):
    name: str
    directory: str
    objective_prompt: str
    pattern: str = "*"
    cooldown_seconds: float = 5.0


def make_event_tools(ctx) -> list[StructuredTool]:
    notif = NotificationManager(ctx.db)
    bus = getattr(ctx, "events", None) or EventBus(ctx.db)
    ctx.events = bus

    def notify_user(title: str, body: str, priority: str = "normal") -> str:
        item = notif.notify(title, body, priority=priority, source="agent")
        return json.dumps(item)

    def event_watch_create(name: str, directory: str, objective_prompt: str,
                           pattern: str = "*", cooldown_seconds: float = 5.0) -> str:
        bus.add_directory_watch(directory, pattern=pattern, interval=2.0)
        sub = bus.subscriptions.add(
            name, "file.changed", objective_prompt,
            source="watcher", filter_spec={"directory": str(Path(directory))},
            cooldown_seconds=cooldown_seconds,
        )
        return json.dumps(sub, indent=2)

    def event_subscriptions_list() -> str:
        return json.dumps({"subscriptions": bus.subscriptions.list()}, indent=2)

    return [
        StructuredTool.from_function(
            func=notify_user,
            name="notify_user",
            description="Send a prioritized proactive notification to the user (visible in CLI and web dashboard).",
            args_schema=NotifyArgs,
        ),
        StructuredTool.from_function(
            func=event_watch_create,
            name="event_watch_create",
            description="Watch a directory for file changes and automatically trigger an autonomous objective.",
            args_schema=EventWatchArgs,
        ),
        StructuredTool.from_function(
            func=event_subscriptions_list,
            name="event_subscriptions_list",
            description="List persisted event subscriptions and trigger counts.",
        ),
    ]
