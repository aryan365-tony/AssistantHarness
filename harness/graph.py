"""LangGraph workflow: the main agent loop."""
from __future__ import annotations
from langgraph.graph import StateGraph, START, END
from .state import HarnessState
from .agents import llm_step, execute_tool_calls
from .context import plan_window, windowed_view, build_ledger

def build_graph(ctx, checkpointer=None):
    async def agent_node(state):
        iteration = state.get("iteration", 0) + 1
        if iteration > ctx.config.max_steps:
            return {"messages": state["messages"],
                    "result": f"Paused after {ctx.config.max_steps} model turns. Resume to continue.",
                    "done": False, "paused": True, "iteration": iteration - 1}
        history = state["messages"]
        start = plan_window(history, state.get("window_start", 0), ctx.config.context_budget_chars,
                            ctx.config.max_tool_output_chars)
        messages = windowed_view(history, start, ctx.config.max_tool_output_chars)
        ledger = build_ledger(history, start)
        if ledger:
            # Merge into the existing system message: keeps one system message and a stable prefix.
            first = next((i for i, m in enumerate(messages) if m["role"] == "system"), None)
            if first is None:
                messages = [{"role": "system", "content": ledger}] + messages
            else:
                messages[first] = dict(messages[first], content=messages[first]["content"] + "\n\n" + ledger)
        openai_tools = ctx.registry.as_openai_tools()
        resp = await llm_step(messages, openai_tools, ctx, "orchestrator")
        if resp["tool_calls"]:
            messages = state["messages"] + [{"role": "assistant", "content": resp["content"] or None,
                             "tool_calls": resp["tool_calls"]}]
            return {"messages": messages, "iteration": iteration, "done": False, "window_start": start}
        else:
            messages = state["messages"] + [{"role": "assistant", "content": resp["content"]}]
            return {"messages": messages, "result": resp["content"], "done": True,
                    "iteration": iteration, "window_start": start}

    async def tools_node(state):
        messages = state["messages"]
        last = messages[-1]
        tool_calls = last.get("tool_calls", [])
        tool_msgs = await execute_tool_calls(tool_calls, ctx.registry, ctx, "orchestrator")
        messages = messages + tool_msgs
        return {"messages": messages}

    def route_after_agent(state):
        if state.get("done") or state.get("paused"):
            return "end"
        return "tools"

    workflow = StateGraph(HarnessState)
    workflow.add_node("agent", agent_node)
    workflow.add_node("tools", tools_node)
    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges("agent", route_after_agent, {"tools": "tools", "end": END})
    workflow.add_edge("tools", "agent")
    return workflow.compile(checkpointer=checkpointer)

# AsyncSqliteSaver is used as an async context manager in the CLI.
