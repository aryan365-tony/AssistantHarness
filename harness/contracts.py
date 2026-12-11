"""Authoritative v0.3 execution contracts: typed statuses, ToolResultEnvelope, verification, and cancellation."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class ToolStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class ObjectiveStatus(str, Enum):
    COMPLETED_VERIFIED = "COMPLETED_VERIFIED"
    COMPLETED_UNVERIFIED = "COMPLETED_UNVERIFIED"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"


class TaskStatus(str, Enum):
    CREATED = "CREATED"
    QUEUED = "QUEUED"
    PLANNING = "PLANNING"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    VERIFYING = "VERIFYING"
    RETRYING = "RETRYING"
    PAUSING = "PAUSING"
    PAUSED = "PAUSED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"


TERMINAL_TASK_STATUSES = frozenset({
    TaskStatus.COMPLETED.value,
    TaskStatus.PARTIAL.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELLED.value,
})

VALID_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "CREATED": frozenset({"QUEUED", "PLANNING", "WAITING", "CANCELLED", "CANCELLING", "FAILED", "BLOCKED"}),
    "QUEUED": frozenset({"PLANNING", "RUNNING", "WAITING", "PAUSING", "PAUSED", "CANCELLING", "CANCELLED", "FAILED", "BLOCKED"}),
    "PLANNING": frozenset({"QUEUED", "RUNNING", "WAITING", "RETRYING", "PAUSING", "PAUSED", "CANCELLING", "CANCELLED", "FAILED", "BLOCKED"}),
    "RUNNING": frozenset({"VERIFYING", "WAITING", "RETRYING", "PAUSING", "PAUSED", "CANCELLING", "CANCELLED", "COMPLETED", "PARTIAL", "FAILED", "BLOCKED"}),
    "WAITING": frozenset({"QUEUED", "RUNNING", "RETRYING", "PAUSING", "PAUSED", "CANCELLING", "CANCELLED", "FAILED", "BLOCKED"}),
    "VERIFYING": frozenset({"COMPLETED", "PARTIAL", "FAILED", "RETRYING", "CANCELLING", "CANCELLED", "BLOCKED"}),
    "RETRYING": frozenset({"RUNNING", "QUEUED", "WAITING", "PAUSING", "PAUSED", "CANCELLING", "CANCELLED", "FAILED", "BLOCKED"}),
    "PAUSING": frozenset({"PAUSED", "CANCELLING", "CANCELLED", "FAILED"}),
    "PAUSED": frozenset({"QUEUED", "RUNNING", "CANCELLING", "CANCELLED", "FAILED"}),
    "CANCELLING": frozenset({"CANCELLED", "FAILED"}),
    "BLOCKED": frozenset({"QUEUED", "WAITING", "CANCELLING", "CANCELLED", "FAILED"}),
    "COMPLETED": frozenset(),
    "PARTIAL": frozenset({"QUEUED", "RETRYING"}),
    "FAILED": frozenset({"QUEUED", "RETRYING"}),
    "CANCELLED": frozenset(),
}


@dataclass
class ToolResultEnvelope:
    execution_id: str
    task_id: str
    tool_name: str
    tool_version: str = "1.0.0"
    status: str = ToolStatus.SUCCEEDED.value
    output: str = ""
    error: str = ""
    error_type: str = ""
    exit_code: int | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float = field(default_factory=time.time)
    duration: float = 0.0
    artifacts: list[str] = field(default_factory=list)
    retryable: bool = False
    observations: dict[str, Any] = field(default_factory=dict)
    verification_result: str = "unverified"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def ok(self) -> bool:
        return self.status == ToolStatus.SUCCEEDED.value


_EXIT_CODE_RE = re.compile(r"---\s*exit code:\s*(-?\d+)\s*---")


def classify_tool_output(
    tool_name: str,
    raw_text: str,
    *,
    execution_id: str = "",
    task_id: str = "",
    tool_version: str = "1.0.0",
    started_at: float | None = None,
    finished_at: float | None = None,
    artifacts: list[str] | None = None,
    exc: BaseException | None = None,
) -> ToolResultEnvelope:
    """Authoritatively normalize any tool output or exception into a ToolResultEnvelope."""
    t0 = started_at if started_at is not None else time.time()
    t1 = finished_at if finished_at is not None else time.time()
    dur = max(0.0, round(t1 - t0, 4))
    eid = execution_id or f"exec-{uuid.uuid4().hex[:10]}"
    text = raw_text if raw_text is not None else ""
    arts = list(artifacts or [])

    if exc is not None:
        if isinstance(exc, asyncio.CancelledError):
            status = ToolStatus.CANCELLED.value
        elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            status = ToolStatus.TIMED_OUT.value
        else:
            status = ToolStatus.FAILED.value
        return ToolResultEnvelope(
            execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
            status=status, output=text, error=f"{type(exc).__name__}: {exc}",
            error_type=type(exc).__name__, started_at=t0, finished_at=t1, duration=dur,
            artifacts=arts, retryable=status == ToolStatus.TIMED_OUT.value,
            verification_result="failed",
        )

    # Check terminal exit codes and timeouts explicitly
    exit_code: int | None = None
    m_exit = _EXIT_CODE_RE.search(text)
    if m_exit:
        exit_code = int(m_exit.group(1))
        if exit_code != 0:
            return ToolResultEnvelope(
                execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
                status=ToolStatus.FAILED.value, output=text,
                error=f"Command exited with code {exit_code}", error_type="NonZeroExitCode",
                exit_code=exit_code, started_at=t0, finished_at=t1, duration=dur,
                artifacts=arts, retryable=False, verification_result="failed",
            )
        return ToolResultEnvelope(
            execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
            status=ToolStatus.SUCCEEDED.value, output=text, exit_code=0,
            started_at=t0, finished_at=t1, duration=dur, artifacts=arts,
            verification_result="exit_code_0",
        )

    if text.startswith("--- TIMEOUT"):
        return ToolResultEnvelope(
            execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
            status=ToolStatus.TIMED_OUT.value, output=text, error=text.splitlines()[0],
            error_type="TimeoutError", started_at=t0, finished_at=t1, duration=dur,
            artifacts=arts, retryable=True, verification_result="timed_out",
        )

    if text.startswith(("Error:", "Error ", "Invalid tool arguments:", "--- ERROR")):
        return ToolResultEnvelope(
            execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
            status=ToolStatus.FAILED.value, output=text, error=text.splitlines()[0][:400],
            error_type="ToolError", started_at=t0, finished_at=t1, duration=dur,
            artifacts=arts, retryable=False, verification_result="failed",
        )

    if text.startswith(("Cancelled", "Task cancelled")):
        return ToolResultEnvelope(
            execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
            status=ToolStatus.CANCELLED.value, output=text, error=text[:200],
            error_type="Cancelled", started_at=t0, finished_at=t1, duration=dur,
            artifacts=arts, retryable=False, verification_result="cancelled",
        )

    # Structured JSON responses from tools (desktop, browser, remote, meta_tool, etc.)
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                if obj.get("ok") is False or obj.get("error"):
                    err_msg = str(obj.get("error") or obj.get("detail") or "Tool returned error payload")
                    return ToolResultEnvelope(
                        execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
                        status=ToolStatus.FAILED.value, output=text, error=err_msg,
                        error_type="StructuredError", started_at=t0, finished_at=t1, duration=dur,
                        artifacts=arts, observations=obj, verification_result="failed",
                    )
                st = str(obj.get("status", "")).lower()
                if st in {"dispatched_unverified", "not_focused", "not_found", "ambiguous", "timeout", "error", "unsupported"}:
                    return ToolResultEnvelope(
                        execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
                        status=ToolStatus.UNKNOWN.value if st == "dispatched_unverified" else ToolStatus.FAILED.value,
                        output=text, error=str(obj.get("detail") or f"Status: {st}"),
                        error_type="UnverifiedUIState" if st == "dispatched_unverified" else "UIActionFailed",
                        started_at=t0, finished_at=t1, duration=dur, artifacts=arts,
                        observations=obj, verification_result=st,
                    )
                if st in {"verified", "found", "ok", "state_changed"}:
                    return ToolResultEnvelope(
                        execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
                        status=ToolStatus.SUCCEEDED.value, output=text, started_at=t0, finished_at=t1,
                        duration=dur, artifacts=arts, observations=obj, verification_result=st,
                    )
        except ValueError:
            pass

    if not stripped:
        return ToolResultEnvelope(
            execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
            status=ToolStatus.UNKNOWN.value, output="", error="Empty tool output",
            error_type="EmptyOutput", started_at=t0, finished_at=t1, duration=dur,
            artifacts=arts, verification_result="unverified",
        )

    return ToolResultEnvelope(
        execution_id=eid, task_id=task_id, tool_name=tool_name, tool_version=tool_version,
        status=ToolStatus.SUCCEEDED.value, output=text, started_at=t0, finished_at=t1,
        duration=dur, artifacts=arts, verification_result="output_observed",
    )


class CancellationToken:
    """Thread-safe + async cooperative cancellation token with callback propagation."""

    def __init__(self):
        self._cancelled = False
        self.reason = ""
        self._callbacks: list[Callable[[], Any]] = []
        self._async_events: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def cancel(self, reason: str = "Cancelled") -> None:
        if self._cancelled:
            return
        self._cancelled = True
        self.reason = reason
        for cb in list(self._callbacks):
            try:
                cb()
            except Exception:
                pass
        for loop, ev in list(self._async_events):
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass

    def on_cancel(self, cb: Callable[[], Any]) -> None:
        if self._cancelled:
            try:
                cb()
            except Exception:
                pass
        else:
            self._callbacks.append(cb)

    def raise_if_cancelled(self) -> None:
        if self._cancelled:
            raise asyncio.CancelledError(self.reason or "Cancelled")

    async def wait(self) -> None:
        if self._cancelled:
            return
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        self._async_events.append((loop, ev))
        if self._cancelled:
            ev.set()
        await ev.wait()


@dataclass
class SuccessCriterion:
    """Explicit, independently verifiable condition for task/objective completion."""
    kind: str  # file_exists | file_contains | file_hash | exit_code | json_schema | numeric_tolerance | process_absent | custom
    target: str = ""
    expected: Any = None
    tolerance: float = 0.0
    description: str = ""


def evaluate_criterion(criterion: SuccessCriterion, *, workspace: Path,
                       envelopes: list[ToolResultEnvelope] | None = None) -> dict[str, Any]:
    """Independently check a criterion against real filesystem, process, or execution state."""
    kind = criterion.kind
    target = criterion.target
    p = Path(target) if Path(target).is_absolute() else (workspace / target)

    if kind == "file_exists":
        ok = p.exists() and p.is_file()
        return {"kind": kind, "target": target, "passed": ok, "detail": "exists" if ok else "missing"}

    if kind == "file_contains":
        if not p.exists() or not p.is_file():
            return {"kind": kind, "target": target, "passed": False, "detail": "file missing"}
        txt = p.read_text(encoding="utf-8", errors="replace")
        ok = str(criterion.expected or "") in txt
        return {"kind": kind, "target": target, "passed": ok, "detail": "matched" if ok else "expected text absent"}

    if kind == "file_hash":
        if not p.exists() or not p.is_file():
            return {"kind": kind, "target": target, "passed": False, "detail": "file missing"}
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        ok = digest == str(criterion.expected)
        return {"kind": kind, "target": target, "passed": ok, "detail": f"sha256={digest}"}

    if kind == "json_schema":
        if not p.exists():
            return {"kind": kind, "target": target, "passed": False, "detail": "file missing"}
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"kind": kind, "target": target, "passed": False, "detail": f"invalid json: {exc}"}
        required_keys = criterion.expected if isinstance(criterion.expected, list) else []
        ok = isinstance(obj, dict) and all(k in obj for k in required_keys)
        return {"kind": kind, "target": target, "passed": ok, "detail": "schema matched" if ok else "missing keys"}

    if kind == "numeric_tolerance":
        try:
            actual = float(p.read_text(encoding="utf-8").strip()) if p.exists() else float(target)
            exp = float(criterion.expected)
            ok = abs(actual - exp) <= float(criterion.tolerance)
            return {"kind": kind, "target": target, "passed": ok, "detail": f"actual={actual}, expected={exp}"}
        except Exception as exc:
            return {"kind": kind, "target": target, "passed": False, "detail": str(exc)}

    if kind == "exit_code":
        envs = envelopes or []
        matching = [e for e in envs if e.tool_name in {"terminal", "terminal_run", "test_runner"} and e.exit_code is not None]
        if not matching:
            return {"kind": kind, "target": target, "passed": False, "detail": "no terminal exit code recorded"}
        exp_code = int(criterion.expected if criterion.expected is not None else 0)
        ok = matching[-1].exit_code == exp_code
        return {"kind": kind, "target": target, "passed": ok, "detail": f"exit_code={matching[-1].exit_code}"}

    return {"kind": kind, "target": target, "passed": False, "detail": f"unsupported criterion kind: {kind}"}
