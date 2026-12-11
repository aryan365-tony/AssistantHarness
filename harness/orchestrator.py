"""Adaptive execution modes, executable PlanStep DAG, loop detection, and authoritative verification."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .contracts import (
    ObjectiveStatus,
    SuccessCriterion,
    ToolResultEnvelope,
    ToolStatus,
    classify_tool_output,
    evaluate_criterion,
)

MODE_CONVERSATIONAL = "conversational"
MODE_DIRECT = "direct"
MODE_STRUCTURED = "structured"
MODE_AUTONOMOUS = "autonomous"
MODE_COMPUTER_USE = "computer_use"
MODE_RESEARCH = "research"

# Backward-compatible aliases
ROUTE_CONVERSATIONAL = MODE_CONVERSATIONAL
ROUTE_SINGLE_TOOL = MODE_DIRECT
ROUTE_MULTI_STEP = MODE_STRUCTURED
ROUTE_CODING = MODE_STRUCTURED
ROUTE_RESEARCH = MODE_RESEARCH
ROUTE_DESKTOP = MODE_COMPUTER_USE
ROUTE_SCHEDULED = MODE_AUTONOMOUS
ROUTE_LONG_RUNNING = MODE_AUTONOMOUS


def classify_request(text: str) -> str:
    """Adaptive execution mode classifier influencing orchestration, schemas, and verification."""
    low = (text or "").strip().lower()
    if not low:
        return MODE_CONVERSATIONAL
    if any(k in low for k in (
        "every morning", "every day", "every hour", "schedule ", "remind me", "cron",
        "recurring", "monitor ", "watch ", "daemon", "24/7", "continuously",
    )):
        return MODE_AUTONOMOUS
    if any(k in low for k in (
        "desktop", "window", "click ", "screenshot", "at-spi", "open the app",
        "browser", "website", "fill the form", "mousepad", "gedit",
    )):
        return MODE_COMPUTER_USE
    if any(k in low for k in (
        "research", "compare sources", "investigate online", "literature", "find citations",
    )):
        return MODE_RESEARCH
    if any(k in low for k in (
        "implement", "refactor", "debug", "architect", "pipeline", "multi-step",
        "end-to-end", "fix the failing", "fix ", "test ", "build ", "deploy", "pytest",
    )):
        return MODE_STRUCTURED
    if any(k in low for k in (
        "read", "write", "edit", "check", "run", "list", "find", "search",
        "file", "dir", "install", "create", "remember", "recall", "status", "curl", "http",
    )):
        return MODE_DIRECT
    if (len(low.split()) <= 12 and "?" in low) or len(low.split()) <= 6:
        return MODE_CONVERSATIONAL
    return MODE_DIRECT


@dataclass
class PlanStep:
    id: str
    objective: str
    agent: str = "orchestrator"
    depends_on: list[str] = field(default_factory=list)
    required_capabilities: list[str] = field(default_factory=list)
    input_refs: list[str] = field(default_factory=list)
    expected_output: str = ""
    verification_criteria: list[dict[str, Any]] = field(default_factory=list)
    condition: str = ""                 # e.g., "on_success:step_1" or "on_failure:step_1"
    max_retries: int = 1
    attempts: int = 0
    budget_seconds: float = 120.0
    deadline: float | None = None
    status: str = "PENDING"             # PENDING | RUNNING | COMPLETED | FAILED | SKIPPED
    result: str = ""
    error: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    # Backward-compatible alias
    @property
    def title(self) -> str:
        return self.objective

    @property
    def role(self) -> str:
        return self.agent

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ExecutablePlan:
    """Validated dependency-aware DAG of PlanSteps supporting parallel/conditional execution and revision."""

    def __init__(self, steps: list[PlanStep] | None = None):
        self.steps: list[PlanStep] = list(steps or [])
        self._by_id: dict[str, PlanStep] = {s.id: s for s in self.steps}
        self.validate()

    def validate(self) -> None:
        seen_ids: set[str] = set()
        for s in self.steps:
            if not s.id:
                raise ValueError("PlanStep must have a non-empty id")
            if s.id in seen_ids:
                raise ValueError(f"Duplicate PlanStep id: {s.id}")
            seen_ids.add(s.id)
        for s in self.steps:
            for dep in s.depends_on:
                if dep not in seen_ids:
                    raise ValueError(f"PlanStep '{s.id}' depends on unknown step '{dep}'")
        # Cycle detection via Kahn / DFS
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(nid: str) -> None:
            if nid in visited:
                return
            if nid in visiting:
                raise ValueError(f"Cycle detected in plan involving '{nid}'")
            visiting.add(nid)
            for dep in self._by_id[nid].depends_on:
                dfs(dep)
            visiting.remove(nid)
            visited.add(nid)

        for s in self.steps:
            dfs(s.id)

    def get(self, step_id: str) -> PlanStep | None:
        return self._by_id.get(step_id)

    def insert_step(self, step: PlanStep) -> None:
        self.steps.append(step)
        self._by_id[step.id] = step
        self.validate()

    def revise_preserving_completed(self, new_steps: list[PlanStep]) -> None:
        """Replace non-completed steps while keeping COMPLETED step results intact."""
        completed = {s.id: s for s in self.steps if s.status == "COMPLETED"}
        merged: list[PlanStep] = []
        for s in new_steps:
            if s.id in completed:
                merged.append(completed[s.id])
            else:
                merged.append(s)
        self.steps = merged
        self._by_id = {s.id: s for s in self.steps}
        self.validate()

    def _condition_satisfied(self, step: PlanStep) -> tuple[bool, str]:
        if not step.condition:
            return True, ""
        cond = step.condition.strip()
        if ":" in cond:
            kind, target_id = cond.split(":", 1)
            target = self._by_id.get(target_id.strip())
            if target is None:
                return False, f"condition target {target_id} missing"
            if kind == "on_success":
                return (target.status == "COMPLETED", f"requires {target_id} COMPLETED")
            if kind == "on_failure":
                return (target.status == "FAILED", f"requires {target_id} FAILED")
        return True, ""

    def propagate_failures(self) -> list[str]:
        """Mark steps SKIPPED/FAILED if upstream dependencies failed (unless conditional on_failure)."""
        changed: list[str] = []
        for s in self.steps:
            if s.status != "PENDING":
                continue
            if s.condition.startswith("on_failure:"):
                dep_id = s.condition.split(":", 1)[1].strip()
                dep = self._by_id.get(dep_id)
                if dep and dep.status == "COMPLETED":
                    s.status = "SKIPPED"
                    s.error = f"Skipped because {dep_id} succeeded"
                    changed.append(s.id)
                continue
            failed_deps = [
                d for d in s.depends_on
                if self._by_id[d].status in {"FAILED", "SKIPPED"}
            ]
            if failed_deps:
                s.status = "SKIPPED"
                s.error = f"Blocked by upstream failure/skip: {', '.join(failed_deps)}"
                changed.append(s.id)
        return changed

    def ready_steps(self) -> list[PlanStep]:
        self.propagate_failures()
        ready = []
        for s in self.steps:
            if s.status != "PENDING":
                continue
            if any(self._by_id[d].status != "COMPLETED" for d in s.depends_on if not s.condition.startswith("on_failure:")):
                continue
            if s.condition.startswith("on_failure:"):
                dep_id = s.condition.split(":", 1)[1].strip()
                if self._by_id[dep_id].status not in {"FAILED"}:
                    continue
            ok, reason = self._condition_satisfied(s)
            if not ok:
                continue
            ready.append(s)
        return ready

    def is_finished(self) -> bool:
        return all(s.status in {"COMPLETED", "FAILED", "SKIPPED"} for s in self.steps)

    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for s in self.steps:
            counts[s.status] = counts.get(s.status, 0) + 1
        return {"total": len(self.steps), "counts": counts, "steps": [s.to_dict() for s in self.steps]}

    async def execute(
        self,
        runner: Callable[[PlanStep, dict[str, str]], Awaitable[dict[str, Any]]],
        *,
        max_concurrency: int = 2,
        workspace: Path | None = None,
    ) -> dict[str, Any]:
        """Execute ready steps in parallel batches honoring dependencies, retries, and verification."""
        sem = asyncio.Semaphore(max(1, max_concurrency))
        outputs: dict[str, str] = {s.id: s.result for s in self.steps if s.status == "COMPLETED"}

        async def _run_step(step: PlanStep) -> None:
            async with sem:
                step.status = "RUNNING"
                while step.attempts <= step.max_retries:
                    step.attempts += 1
                    inputs = {ref: outputs.get(ref, "") for ref in step.input_refs}
                    try:
                        res = await asyncio.wait_for(runner(step, inputs), timeout=step.budget_seconds)
                    except asyncio.TimeoutError:
                        res = {"ok": False, "error": f"Step '{step.id}' timed out after {step.budget_seconds}s"}
                    except Exception as exc:
                        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

                    ok = bool(res.get("ok", False))
                    if ok and step.verification_criteria and workspace is not None:
                        checks = [
                            evaluate_criterion(SuccessCriterion(**c), workspace=workspace)
                            for c in step.verification_criteria
                        ]
                        if not all(c["passed"] for c in checks):
                            ok = False
                            res["error"] = f"Step verification failed: {checks}"
                            step.evidence = {"criteria": checks}

                    if ok:
                        step.status = "COMPLETED"
                        step.result = str(res.get("result", ""))
                        outputs[step.id] = step.result
                        if not step.evidence:
                            step.evidence = res.get("evidence", {})
                        return
                    step.error = str(res.get("error", "Step failed"))
                step.status = "FAILED"

        while not self.is_finished():
            batch = self.ready_steps()
            if not batch:
                # Deadlocked/remaining conditional steps cannot run
                for s in self.steps:
                    if s.status == "PENDING":
                        s.status = "SKIPPED"
                        s.error = s.error or "Unmet dependencies or condition"
                break
            await asyncio.gather(*(_run_step(st) for st in batch))

        failed = [s for s in self.steps if s.status == "FAILED"]
        completed = [s for s in self.steps if s.status == "COMPLETED"]
        if not failed and completed:
            status = ObjectiveStatus.COMPLETED_VERIFIED.value
        elif completed and failed:
            status = ObjectiveStatus.PARTIALLY_COMPLETED.value
        elif failed:
            status = ObjectiveStatus.FAILED.value
        else:
            status = ObjectiveStatus.BLOCKED.value
        return {"objective_status": status, **self.summary()}


class LoopDetector:
    """Detect repeated identical failing calls or oscillating tool loops."""

    def __init__(self, max_identical: int = 3, max_failures: int = 5):
        self.max_identical = max_identical
        self.max_failures = max_failures
        self.history: list[tuple[str, str, bool]] = []
        self.consecutive_failures = 0

    @staticmethod
    def _sig(name: str, args_raw: str) -> str:
        norm = re.sub(r"\s+", " ", (args_raw or "").strip())
        return hashlib.sha1(f"{name}:{norm}".encode("utf-8", errors="replace")).hexdigest()[:16]

    def record(self, name: str, args_raw: str, result: str, envelope: ToolResultEnvelope | None = None) -> str | None:
        if envelope is not None:
            is_err = envelope.status in {
                ToolStatus.FAILED.value, ToolStatus.TIMED_OUT.value,
                ToolStatus.CANCELLED.value, ToolStatus.UNKNOWN.value,
            }
        else:
            env = classify_tool_output(name, result)
            is_err = not env.ok
        sig = self._sig(name, args_raw)
        self.history.append((name, sig, is_err))
        if is_err:
            self.consecutive_failures += 1
        else:
            self.consecutive_failures = 0

        recent_same = sum(1 for _, s, _ in self.history[-self.max_identical - 1:] if s == sig)
        if len(self.history) >= self.max_identical and all(
            s == sig for _, s, _ in self.history[-self.max_identical:]
        ):
            return (
                f"Loop guard: tool '{name}' was called {self.max_identical} times identically. "
                "Stop repeating the exact same call; inspect state, change arguments, or choose a different tool."
            )
        if self.consecutive_failures >= self.max_failures:
            return (
                f"Failure guard: {self.consecutive_failures} consecutive tool errors occurred. "
                "Replan from observed errors or summarize the blocker clearly."
            )
        if recent_same > self.max_identical:
            return f"Loop guard: repeated calls to '{name}' detected; verify prior output before calling again."
        return None


def verify_completion(
    messages: list[dict],
    final_text: str,
    *,
    envelopes: list[ToolResultEnvelope] | None = None,
    criteria: list[SuccessCriterion] | None = None,
    workspace: Path | None = None,
    cancelled: bool = False,
) -> dict[str, Any]:
    """Authoritative, evidence-based verification across tool calls, envelopes, and explicit criteria."""
    if cancelled:
        return {
            "objective_status": ObjectiveStatus.CANCELLED.value,
            "tool_calls": 0,
            "tool_succeeded": 0,
            "tool_failures": 0,
            "missing_results": 0,
            "files_modified": [],
            "verified_checks": [],
            "criteria_results": [],
            "has_evidence": False,
            "reply_length": len(final_text or ""),
        }

    tool_calls: list[dict] = []
    tool_results: dict[str, str] = {}
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                tool_calls.append(tc)
        elif m.get("role") == "tool":
            tool_results[m.get("tool_call_id", "")] = m.get("content", "")

    env_by_id = {e.execution_id: e for e in (envelopes or [])}
    derived_envelopes: list[ToolResultEnvelope] = []
    missing_results = 0
    tool_failures = 0
    tool_succeeded = 0
    writes: list[str] = []
    checks: list[str] = []

    for tc in tool_calls:
        cid = tc.get("id", "")
        name = tc.get("function", {}).get("name", "")
        if cid not in tool_results and cid not in env_by_id:
            missing_results += 1
            tool_failures += 1
            derived_envelopes.append(ToolResultEnvelope(
                execution_id=cid or "missing",
                task_id="",
                tool_name=name,
                status=ToolStatus.UNKNOWN.value,
                error="Missing tool result for tool call",
                error_type="MissingToolResult",
                verification_result="missing",
            ))
            continue

        raw = tool_results.get(cid, "")
        env = env_by_id.get(cid) or classify_tool_output(name, raw, execution_id=cid)
        derived_envelopes.append(env)

        if env.ok:
            tool_succeeded += 1
            if name in {"write_file", "edit_file", "file_write", "file_edit"}:
                try:
                    args = json.loads(tc.get("function", {}).get("arguments") or "{}")
                    path_str = args.get("path", "")
                    if path_str:
                        if workspace is not None:
                            p = Path(path_str) if Path(path_str).is_absolute() else (workspace / path_str)
                            if p.exists():
                                writes.append(path_str)
                        else:
                            writes.append(path_str)
                except ValueError:
                    pass
            if name in {"terminal", "terminal_run", "test_runner", "desktop_act", "desktop_wait", "browser_act"}:
                if env.exit_code == 0 or env.verification_result in {"verified", "found", "state_changed", "output_observed"}:
                    checks.append(name)
        else:
            tool_failures += 1

    # Evaluate explicit independent success criteria if provided
    criteria_results: list[dict[str, Any]] = []
    if criteria and workspace is not None:
        for crit in criteria:
            criteria_results.append(evaluate_criterion(crit, workspace=workspace, envelopes=derived_envelopes))

    total = len(tool_calls)
    criteria_all_passed = all(c["passed"] for c in criteria_results) if criteria_results else True
    criteria_any_failed = any(not c["passed"] for c in criteria_results)

    if total == 0:
        if criteria_results:
            obj_status = ObjectiveStatus.COMPLETED_VERIFIED.value if criteria_all_passed else ObjectiveStatus.FAILED.value
        else:
            obj_status = ObjectiveStatus.COMPLETED_UNVERIFIED.value if (final_text or "").strip() else ObjectiveStatus.FAILED.value
    else:
        if missing_results > 0:
            obj_status = ObjectiveStatus.FAILED.value if tool_succeeded == 0 else ObjectiveStatus.PARTIALLY_COMPLETED.value
        elif criteria_any_failed:
            obj_status = ObjectiveStatus.FAILED.value if tool_succeeded == 0 else ObjectiveStatus.PARTIALLY_COMPLETED.value
        elif tool_failures == 0 and tool_succeeded > 0:
            obj_status = ObjectiveStatus.COMPLETED_VERIFIED.value
        elif tool_succeeded > 0 and tool_failures > 0:
            obj_status = ObjectiveStatus.PARTIALLY_COMPLETED.value
        else:
            obj_status = ObjectiveStatus.FAILED.value

    has_evidence = (
        obj_status == ObjectiveStatus.COMPLETED_VERIFIED.value
        or (total == 0 and not criteria_results and bool((final_text or "").strip()))
    )
    return {
        "objective_status": obj_status,
        "tool_calls": total,
        "tool_succeeded": tool_succeeded,
        "tool_failures": tool_failures,
        "missing_results": missing_results,
        "files_modified": sorted(set(writes)),
        "verified_checks": checks,
        "criteria_results": criteria_results,
        "has_evidence": has_evidence,
        "reply_length": len(final_text or ""),
    }


def evaluate_experience(ctx: Any, task: str, messages: list[dict], outcome: str,
                        verification: dict[str, Any] | None = None, *, ok: bool | None = None) -> dict[str, Any] | None:
    """Persist structured lessons from verified multi-step runs into procedural/episodic memory."""
    memory = getattr(ctx, "memory", None)
    if memory is None:
        return verification
    ver = verification or verify_completion(messages, outcome, workspace=getattr(ctx, "working_dir", None))
    if ver["tool_calls"] < 2:
        return ver
    succeeded = (ver["objective_status"] == ObjectiveStatus.COMPLETED_VERIFIED.value) if ok is None else ok

    tool_names = []
    error_snippets = []
    tool_results = {m.get("tool_call_id", ""): m.get("content", "") for m in messages if m["role"] == "tool"}
    for m in messages:
        for tc in m.get("tool_calls", []) or []:
            fn = tc.get("function", {}).get("name", "")
            if fn:
                tool_names.append(fn)
            res = tool_results.get(tc.get("id", ""), "")
            env = classify_tool_output(fn, res, execution_id=tc.get("id", ""))
            if not env.ok and env.error:
                error_snippets.append(f"{fn}: {env.error[:120]}")

    unique_tools = list(dict.fromkeys(tool_names))
    project_id = str(getattr(ctx, "working_dir", getattr(ctx.config, "PROJECT_ROOT", "")))
    summary = (
        f"Task: {task[:180]} | Status: {ver['objective_status']} | "
        f"Tools: {', '.join(unique_tools[:8])}"
    )
    if error_snippets:
        summary += f" | Errors: {'; '.join(error_snippets[:3])}"
    try:
        memory.remember(
            content=summary,
            category="procedural" if (succeeded and unique_tools) else "episodic",
            scope="project" if project_id else "global",
            project_id=project_id,
            source="observed",
            confidence=0.85 if succeeded else 0.7,
            importance=0.75 if ver["verified_checks"] else 0.55,
            entities=unique_tools[:6],
            evidence=f"status={ver['objective_status']}, tools={ver['tool_calls']}, failures={ver['tool_failures']}",
        )
    except Exception:
        pass
    return ver
