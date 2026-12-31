"""LangGraph workflow: adaptive modes, executable PlanStep DAGs, authoritative verification."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph

from .agents import execute_tool_calls, llm_step, run_sub_agent
from .context import (
    build_ledger,
    compact_dropped_history,
    effective_char_budget,
    load_project_instructions,
    plan_window,
    windowed_view,
)
from .contracts import ObjectiveStatus, SuccessCriterion, ToolResultEnvelope
from .ctx import CURRENT_TASK_CTX, get_active_task_ctx
from .orchestrator import (
    ExecutablePlan,
    LoopDetector,
    MODE_AUTONOMOUS,
    MODE_COMPUTER_USE,
    MODE_CONVERSATIONAL,
    MODE_DIRECT,
    MODE_RESEARCH,
    MODE_STRUCTURED,
    PlanStep,
    classify_request,
    evaluate_experience,
    verify_completion,
)
from .skills import skills_context
from .state import HarnessState


def _merge_into_system(messages: list[dict], block: str) -> list[dict]:
    if not block:
        return messages
    first = next((i for i, m in enumerate(messages) if m["role"] == "system"), None)
    if first is None:
        return [{"role": "system", "content": block}] + messages
    if block in messages[first]["content"]:
        return messages
    out = list(messages)
    out[first] = dict(out[first], content=out[first]["content"] + "\n\n" + block)
    return out


def _detect_loop_advisory(history: list[dict]) -> str:
    detector = LoopDetector(max_identical=3, max_failures=5)
    results = {m.get("tool_call_id"): m.get("content") or "" for m in history if m["role"] == "tool"}
    advisory = None
    for m in history[-16:]:
        for tc in m.get("tool_calls", []) or []:
            name = tc.get("function", {}).get("name", "")
            if name == "read_file":
                continue
            args = tc.get("function", {}).get("arguments") or "{}"
            res = results.get(tc.get("id"), "")
            hint = detector.record(name, args, res)
            if hint:
                advisory = hint
    return advisory or ""


def _select_tools_for_mode(ctx: Any, route: str) -> list[dict]:
    if not hasattr(ctx.registry, "as_openai_tools"):
        return []
    if route == MODE_CONVERSATIONAL and ctx.config.get("dynamic_tool_discovery", False):
        # Keep memory + discovery tools so conversational turns can still fetch/activate tools on demand
        return ctx.registry.as_openai_tools_for(["memory_search", "memory_save", "discover_tools", "activate_tools"])
    if hasattr(ctx.registry, "active_openai_tools") and ctx.config.get("dynamic_tool_discovery", False):
        return ctx.registry.active_openai_tools()
    return ctx.registry.as_openai_tools()


async def execute_plan_dag(ctx: Any, plan: ExecutablePlan, *, max_concurrency: int = 2) -> dict[str, Any]:
    """Execute a validated ExecutablePlan DAG using real sub-agents or tools."""
    workspace = getattr(ctx, "working_dir", Path(ctx.config.PROJECT_ROOT))
    tctx = get_active_task_ctx() or getattr(ctx, "task_ctx", None)
    cancel_tok = tctx.cancellation if tctx else None

    async def _run_step(step: PlanStep, inputs: dict[str, str]) -> dict[str, Any]:
        if cancel_tok is not None and cancel_tok.is_cancelled:
            raise asyncio.CancelledError(cancel_tok.reason or "Plan cancelled")
        dep_context = ""
        if inputs:
            dep_context = "\n\nInputs from prerequisite steps:\n" + "\n".join(
                f"- {k}: {v[:800]}" for k, v in inputs.items()
            )
        prompt = f"{step.objective}{dep_context}"
        if step.expected_output:
            prompt += f"\n\nExpected output: {step.expected_output}"
        role = step.agent if step.agent in {
            "planner", "coder", "reviewer", "researcher", "explorer", "operator",
            "analyst", "doc_writer", "sysadmin", "troubleshooter", "verifier", "memory_consolidator",
        } else "coder"
        out = await run_sub_agent(
            role, prompt, ctx,
            deadline=(time.monotonic() + step.budget_seconds) if step.budget_seconds else None,
            cancellation=cancel_tok,
        )
        failed = out.startswith(("Error:", "Sub-agent deadline reached", "Sub-agent turn limit reached"))
        return {"ok": not failed, "result": out, "error": out if failed else ""}

    return await plan.execute(_run_step, max_concurrency=max_concurrency, workspace=workspace)


def build_graph(ctx, checkpointer=None):
    async def agent_node(state: HarnessState):
        tctx = get_active_task_ctx() or getattr(ctx, "task_ctx", None)
        cancel_tok = tctx.cancellation if tctx else None
        if cancel_tok is not None and cancel_tok.is_cancelled:
            return {
                "messages": state["messages"],
                "result": f"Task cancelled: {cancel_tok.reason}",
                "done": True,
                "cancelled": True,
                "objective_status": ObjectiveStatus.CANCELLED.value,
                "verification": verify_completion(state["messages"], "", cancelled=True),
            }

        iteration = state.get("iteration", 0) + 1
        if iteration > ctx.config.max_steps:
            return {
                "messages": state["messages"],
                "result": f"Paused after {ctx.config.max_steps} model turns. Resume to continue.",
                "done": False,
                "paused": True,
                "iteration": iteration - 1,
            }

        history = state["messages"]
        prev_start = state.get("window_start", 0)
        budget = effective_char_budget(ctx.config)
        max_tool_out = int(ctx.config.get("max_tool_output_chars", 20000))
        start = plan_window(history, prev_start, budget, max_tool_out)
        notes = list(state.get("notes") or [])
        if start > prev_start:
            notes = compact_dropped_history(history, prev_start, start, notes)

        messages = windowed_view(history, start, max_tool_out)
        ledger = build_ledger(history, start)
        task_text = state.get("task", "")
        route = classify_request(task_text) if iteration == 1 else (state.get("route") or classify_request(task_text))

        # If caller supplied an explicit executable DAG plan, execute it cleanly and report verified summary
        raw_plan = state.get("plan")
        if raw_plan and iteration == 1 and all(s.get("status", "PENDING") == "PENDING" for s in raw_plan):
            steps = [PlanStep(**s) for s in raw_plan]
            ep = ExecutablePlan(steps)
            res_dag = await execute_plan_dag(
                ctx, ep, max_concurrency=int(ctx.config.get("max_concurrent_agents", 2))
            )
            summary_lines = [f"Executed plan ({res_dag['objective_status']}):"]
            for s in res_dag["steps"]:
                summary_lines.append(f"- [{s['status']}] {s['id']} ({s['agent']}): {s['result'] or s['error']}")
            final_text = "\n".join(summary_lines)
            return {
                "messages": state["messages"] + [{"role": "assistant", "content": final_text}],
                "plan": res_dag["steps"],
                "result": final_text,
                "done": True,
                "iteration": iteration,
                "window_start": start,
                "notes": notes,
                "route": route,
                "objective_status": res_dag["objective_status"],
                "verification": {
                    "objective_status": res_dag["objective_status"],
                    "plan_counts": res_dag["counts"],
                    "has_evidence": res_dag["objective_status"] == ObjectiveStatus.COMPLETED_VERIFIED.value,
                },
            }

        # Adaptive enrichment: skip heavy skill/instruction/memory injection on trivial conversational queries
        recalled = "" if iteration == 1 else (state.get("recalled_memory") or "")
        if route != MODE_CONVERSATIONAL:
            skills = skills_context(getattr(ctx, "working_dir", None))
            if skills:
                messages = _merge_into_system(messages, skills)

            project_root = getattr(ctx, "working_dir", ctx.config.get("PROJECT_ROOT"))
            if project_root and budget >= 16000:
                proj_inst = load_project_instructions(project_root, max_chars=1600)
                if proj_inst:
                    messages = _merge_into_system(messages, proj_inst)

            memory = getattr(ctx, "memory", None)
            if memory is not None and task_text and iteration == 1 and not recalled and budget >= 16000:
                try:
                    recalled = memory.format_for_prompt(
                        task_text,
                        project_id=str(project_root or ""),
                        limit=6,
                        max_chars=1800,
                    ) or ""
                except Exception:
                    recalled = ""
            if recalled:
                messages = _merge_into_system(messages, recalled)

        if notes:
            notes_block = "Working memory notes:\n" + "\n".join(f"- {n}" for n in notes)
            messages = _merge_into_system(messages, notes_block)

        advisory = _detect_loop_advisory(history)
        if advisory:
            messages = _merge_into_system(messages, advisory)

        if ledger:
            messages = _merge_into_system(messages, ledger)

        openai_tools = _select_tools_for_mode(ctx, route)
        resp = await llm_step(messages, openai_tools, ctx, "orchestrator")
        if resp["tool_calls"]:
            new_messages = state["messages"] + [{
                "role": "assistant",
                "content": resp["content"] or None,
                "tool_calls": resp["tool_calls"],
            }]
            return {
                "messages": new_messages,
                "iteration": iteration,
                "done": False,
                "window_start": start,
                "notes": notes,
                "route": route,
                "recalled_memory": recalled,
            }

        final_content = resp["content"] or ""
        new_messages = state["messages"] + [{"role": "assistant", "content": final_content}]
        envelopes = [
            ToolResultEnvelope(**e) for e in (state.get("tool_envelopes") or [])
            if isinstance(e, dict)
        ]
        criteria = [
            SuccessCriterion(**c) for c in (state.get("criteria") or [])
            if isinstance(c, dict)
        ]
        workspace = getattr(ctx, "working_dir", ctx.config.get("PROJECT_ROOT"))
        verification = verify_completion(
            new_messages,
            final_content,
            envelopes=envelopes,
            criteria=criteria or None,
            workspace=Path(workspace) if workspace else None,
            cancelled=bool(cancel_tok and cancel_tok.is_cancelled),
        )
        if route != MODE_CONVERSATIONAL:
            evaluate_experience(ctx, task_text, new_messages, final_content, verification=verification)

        return {
            "messages": new_messages,
            "result": final_content,
            "done": True,
            "iteration": iteration,
            "window_start": start,
            "notes": notes,
            "route": route,
            "objective_status": verification["objective_status"],
            "verification": verification,
        }

    async def tools_node(state: HarnessState):
        tctx = get_active_task_ctx() or getattr(ctx, "task_ctx", None)
        cancel_tok = tctx.cancellation if tctx else None
        messages = state["messages"]
        last = messages[-1]
        tool_calls = last.get("tool_calls", [])
        tool_msgs = await execute_tool_calls(
            tool_calls, ctx.registry, ctx, "orchestrator", cancellation=cancel_tok
        )
        prior_envs = list(state.get("tool_envelopes") or [])
        new_envs = [e.to_dict() for e in (getattr(ctx, "last_tool_envelopes", []) or [])]
        return {"messages": messages + tool_msgs, "tool_envelopes": prior_envs + new_envs}

    def route_after_agent(state: HarnessState):
        if state.get("done") or state.get("paused") or state.get("cancelled"):
            return "end"
        return "tools"

    workflow = StateGraph(HarnessState)
    workflow.add_node("agent", agent_node)
    workflow.add_node("tools", tools_node)
    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges("agent", route_after_agent, {"tools": "tools", "end": END})
    workflow.add_edge("tools", "agent")
    return workflow.compile(checkpointer=checkpointer)
