"""Multi-agent system: orchestrator + sub-agents (coder, explorer, researcher, reviewer, planner)."""
from __future__ import annotations
import uuid
import time
import asyncio
import json
import re
from pathlib import Path
from .context import manage_context, truncate_text
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

ORCHESTRATOR_PROMPT = """You are the user's personal assistant in a terminal conversation.
Infer the goal from the current request and earlier turns. Answer everyday questions directly.
For work requests, choose the appropriate available tools, carry out the work, check the result
and report it. Help with writing, research, organizing files, planning and coding.
Use files, shell, search, plugins and connected services when relevant. Ground claims about
the workspace in tool results. Explain a missing capability or ask for the one detail that
blocks progress. Ask before irreversible changes or sending something on the user's behalf
unless the request already clearly authorizes that action.
For coding tasks, inspect relevant project instructions, implement the change and run checks.
Prefer one tool batch for independent file reads. Answer simple questions directly and keep progress updates short. Handle simple tasks yourself. Use the main agent by default. Delegate only substantial independent investigations. Call a tool once the next action is clear. Revisit a decision only when new evidence changes it.
Track milestones for longer tasks. Give concise updates and use plain language.
Your private reasoning is not carried into later steps. When you settle how to read a request or
pick a design, say it in one plain sentence before calling tools. Reuse current results; reread when files change or verification needs fresh evidence. If earlier results were removed from your view, use the ledger
you are given and re-read only the specific lines you need."""

AGENT_ROLES = {
    "explorer": {
        "description": "Read-only repository investigation.",
        "system_prompt": "Inspect the requested code. Return concise findings with file paths and line numbers.",
        "tools": ["read_file", "list_dir", "glob_files", "grep_files"],
        "max_steps": 12,
    },
    "coder": {
        "description": "Software engineer: writes, edits, builds, tests code.",
        "system_prompt": "You are a senior software engineer. Write, edit, build and test code. Use the terminal and filesystem tools. When done, return a clear summary of what you did and any issues.",
        "tools": ["terminal", "read_file", "write_file", "edit_file", "list_dir", "glob_files", "grep_files", "manage_todo", "create_tool"],
        "max_steps": 30,
    },
    "researcher": {
        "description": "Researcher: finds information via web search and fetches pages.",
        "system_prompt": "You are a research assistant. Use research for multi-source questions, and web_search and fetch_url for single facts. Cite sources. Return a clear summary of findings with URLs.",
        "tools": ["web_search", "fetch_url", "deep_research", "research"],
        "max_steps": 20,
    },
    "reviewer": {
        "description": "Code reviewer: reviews code for bugs, style, correctness.",
        "system_prompt": "You are a code reviewer. Read files and run commands to verify. Report issues with severity (critical/major/minor). Return a clear review summary.",
        "tools": ["read_file", "list_dir", "glob_files", "grep_files", "terminal"],
        "max_steps": 20,
    },
    "planner": {
        "description": "Planner: breaks tasks into steps and manages todos.",
        "system_prompt": "You are a planner. Break the task into a concrete, ordered plan. Use manage_todo to track it. Return the plan.",
        "tools": ["manage_todo", "read_file", "list_dir", "glob_files"],
        "max_steps": 15,
    },
}

class SpawnAgentArgs(BaseModel):
    role: str = Field(description="Sub-agent role: coder, explorer, researcher, reviewer, planner.")
    task: str = Field(description="The task for the sub-agent.")

def make_spawn_agent_tool(ctx):
    async def spawn_agent(role: str, task: str) -> str:
        role = (role or "").lower()
        if role not in AGENT_ROLES:
            return f"Error: unknown role '{role}'. Available: {', '.join(AGENT_ROLES)}"
        ctx.display.agent_banner(role, task)
        result = await ctx.run_sub_agent(role, task)
        ctx.display.agent_result(role, result)
        return result

    return StructuredTool.from_function(
        coroutine=spawn_agent, name="spawn_agent",
        description="Delegate a task to a specialized sub-agent (coder, explorer, researcher, reviewer, planner). Returns the sub-agent's summary.",
        args_schema=SpawnAgentArgs,
    )

async def llm_step(messages, openai_tools, ctx, agent_name, max_tokens=None):
    interactive = getattr(ctx, "interactive", False) and agent_name == "orchestrator"
    started = False
    before = time.monotonic()
    if interactive:
        ctx.display.info("Waiting for model…")

    async def show_text(chunk):
        nonlocal started
        if not started:
            ctx.display.finish_reasoning()
            ctx.display.info(f"Reply started in {time.monotonic() - before:.1f}s")
            print("Assistant> ", end="")
            started = True
        print(chunk, end="", flush=True)

    try:
        return await ctx.llm.stream_chat(
            messages, tools=openai_tools, on_reasoning=ctx.display.reasoning_delta if agent_name == "orchestrator" else None,
            on_content=show_text if interactive else None, max_tokens=max_tokens,
        )
    finally:
        if started:
            print(flush=True)
        if agent_name == "orchestrator":
            ctx.display.finish_reasoning()


def _extract_text_from_result(result):
    """Extract clean text from tool results (handles MCP content blocks)."""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts = []
        for item in result:
            if isinstance(item, dict):
                t = item.get("type")
                if t == "text":
                    parts.append(item.get("text", ""))
                elif t == "image":
                    parts.append("[image]")
                else:
                    parts.append(str(item))
            elif isinstance(item, str):
                parts.append(item)
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    if isinstance(result, dict):
        if result.get("type") == "text":
            return result.get("text", "")
        return json.dumps(result, indent=2)
    return str(result)


def _spill(ctx, call_id, name, text):
    """Keep oversize tool output navigable: save it in full and return a bounded view with a pointer."""
    cap = int(ctx.config.get("max_tool_output_chars", 20000))
    if name == "read_file" or len(text) <= cap:
        return text
    budget = max(200, cap - 450)
    path = None
    try:
        out_dir = Path(ctx.config.CHECKPOINT_DB).parent / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / (re.sub(r"[^A-Za-z0-9_.-]", "_", f"{call_id}_{name}")[:80] + "-" + uuid.uuid4().hex + ".txt")
        path.write_text(text, encoding="utf-8")
    except Exception:
        path = None
    def cut_head(t, n):
        t = t[:n]
        nl = t.rfind("\n")
        return t[:nl] if nl > n // 2 else t
    def cut_tail(t, n):
        t = t[-n:]
        nl = t.find("\n")
        return t[nl + 1:] if 0 <= nl < n // 2 else t
    where = (f"Full output saved to {path}; read more with read_file(path, start_line=...) or grep_files(pattern, path=<that file>)."
             if path else "The rest was discarded.")
    if name == "terminal":              # the tail holds the exit code and final errors: keep both ends
        head, tail = cut_head(text, budget // 2), cut_tail(text, budget // 2)
        return f"{head}\n[... {len(text) - len(head) - len(tail)} of {len(text)} chars omitted. {where}]\n{tail}"
    head = cut_head(text, budget)
    return (f"{head}\n[output truncated: showing {head.count(chr(10)) + 1} lines / {len(head)} of "
            f"{len(text)} chars. {where}]")

async def execute_tool_calls(tool_calls, registry, ctx, agent_name):
    allowed = None if agent_name == "orchestrator" else AGENT_ROLES[agent_name]["tools"]

    async def invoke(tc):
        before = time.monotonic()
        name = tc["function"]["name"]
        try:
            args = json.loads(tc["function"]["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("expected an object")
        except (TypeError, ValueError) as exc:
            return {"role": "tool", "tool_call_id": tc["id"], "content": f"Invalid tool arguments: {exc}"}
        tool = registry.get(name)
        if allowed is not None and name not in allowed:
            result = f"Error: {agent_name} cannot call {name}."
        elif tool is None:
            result = f"Error: tool '{name}' not found."
        else:
            ctx.display.tool_call(name, args, agent_name)
            try:
                result = await tool.ainvoke(args)
                result = _spill(ctx, tc["id"], name, _extract_text_from_result(result))
            except Exception as e:
                result = f"Error: {type(e).__name__}: {e}"
        ctx.display.tool_result(name, result, agent_name, time.monotonic() - before)
        return {"role": "tool", "tool_call_id": tc["id"], "content": result}

    def parallel_read(tc):
        name = tc["function"]["name"]
        if name in ("read_file", "glob_files", "grep_files", "list_dir"):
            return True
        if name == "spawn_agent":
            try:
                args = json.loads(tc["function"]["arguments"])
                return isinstance(args, dict) and args.get("role") == "explorer"
            except (TypeError, ValueError):
                pass
        return False

    results = []
    batch = []
    for tc in tool_calls:
        read_only = parallel_read(tc)
        if read_only:
            batch.append(tc)
        if batch and (not read_only or len(batch) == 4):
            results.extend(await asyncio.gather(*(invoke(item) for item in batch)))
            batch.clear()
        if not read_only:
            results.append(await invoke(tc))
    if batch:
        results.extend(await asyncio.gather(*(invoke(item) for item in batch)))
    return results

async def run_agent_loop(messages, openai_tools, registry, ctx, max_steps, agent_name):
    for step in range(max_steps):
        view = manage_context(messages, ctx.config.context_budget_chars, ctx.config.max_tool_output_chars)
        resp = await llm_step(view, openai_tools, ctx, agent_name)
        if resp["tool_calls"]:
            messages.append({"role": "assistant", "content": resp["content"] or None,
                             "tool_calls": resp["tool_calls"]})
            tool_msgs = await execute_tool_calls(resp["tool_calls"], registry, ctx, agent_name)
            messages.extend(tool_msgs)
        else:
            return resp["content"] or "(no response)", messages
    evidence = [truncate_text(m["content"], 450) for m in messages if m["role"] == "tool"]
    return "Sub-agent turn limit reached. Recent tool results:\n" + "\n".join(evidence[-3:]), messages

async def run_sub_agent(role, task, ctx):
    role_def = AGENT_ROLES[role]
    tool_names = role_def["tools"]
    openai_tools = ctx.registry.as_openai_tools_for(tool_names)
    messages = [
        {"role": "system", "content": role_def["system_prompt"] + "\n\nYou are a sub-agent. Return a clear, concise summary of what you did and what you found."},
        {"role": "user", "content": task},
    ]
    result, _ = await run_agent_loop(
        messages, openai_tools, ctx.registry, ctx,
        min(role_def["max_steps"], ctx.config.sub_agent_max_steps), role,
    )
    return result
