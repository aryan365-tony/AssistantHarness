"""CLI entry point: harness run / chat / resume / tools / plugins / mcp / config."""
from __future__ import annotations
import argparse, asyncio, hashlib, sys, uuid

from .config import EFFORT_LEVELS, load_config
from .llm import LLMClient
from .display import Display
from .ctx import HarnessContext
from .tools.registry import ToolRegistry
from .tools.terminal import make_terminal_tool
from .tools.filesystem import make_filesystem_tools
from .tools.search import make_search_tools
from .tools.meta_tool import make_meta_tool
from .tools.todo import make_todo_tool
from .plugins import load_plugins, load_created_tools
from .mcp_client import MCPManager
from .agents import make_spawn_agent_tool, run_sub_agent, ORCHESTRATOR_PROMPT
from .graph import build_graph
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

async def build_harness(config):
    display = Display(config.show_reasoning, config.stream_reasoning)
    llm = LLMClient(config.base_url, config.model, config.api_key, config.max_tokens, config.temperature)
    llm.thinking_budget = config.thinking_budget
    llm.reasoning_effort = config.reasoning_effort
    registry = ToolRegistry()
    ctx = HarnessContext(config, llm, display, registry)
    registry.register(make_terminal_tool(config.PROJECT_ROOT, config.terminal_timeout, 50_000_000))
    for t in make_filesystem_tools(config.PROJECT_ROOT, config.max_tool_output_chars):
        registry.register(t)
    for t in make_search_tools(ctx):
        registry.register(t)
    registry.register(make_meta_tool(ctx))
    registry.register(make_todo_tool(ctx))
    registry.register(make_spawn_agent_tool(ctx))
    ctx.loaded_plugins = load_plugins(ctx)
    mcp = MCPManager(config, registry)
    await mcp.load()
    load_created_tools(ctx)

    async def sub_agent_fn(role, task):
        return await run_sub_agent(role, task, ctx)
    ctx.set_sub_agent(sub_agent_fn)
    return ctx, registry, mcp

def configure_session(config, thread_id):
    digest = hashlib.sha256(thread_id.encode()).hexdigest()
    config.STATE_FILE = config.CHECKPOINT_DB.parent / "sessions" / digest / "todos.json"
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 2 * config.max_steps + 5}


async def cmd_run(args):
    config = load_config()
    thread_id = args.thread_id or str(uuid.uuid4())
    graph_config = configure_session(config, thread_id)
    print(f"Thread ID: {thread_id}", flush=True)
    ctx, registry, mcp = await build_harness(config)
    display = ctx.display
    display.task_start(args.task)

    messages = [
        {"role": "system", "content": ORCHESTRATOR_PROMPT},
        {"role": "user", "content": args.task},
    ]
    try:
        async with AsyncSqliteSaver.from_conn_string(str(config.CHECKPOINT_DB)) as checkpointer:
            graph = build_graph(ctx, checkpointer)
            if (await graph.aget_state(graph_config)).values:
                raise SystemExit(f"Thread already exists. Use harness resume --thread-id {thread_id}")
            result = await graph.ainvoke(
                {"messages": messages, "task": args.task, "iteration": 0, "done": False},
                graph_config,
            )
            final = result.get("result", "")
            display.final_answer(final)
            print(f"\nThread ID: {thread_id}  (resume with: harness resume --thread-id {thread_id})")
    finally:
        await mcp.close()
        await ctx.llm.client.close()

CHAT_HELP = """/new starts a separate conversation    /history shows this conversation
/continue resumes unfinished work     /tools lists available actions
/exit saves and closes chat"""


async def chat_loop(ctx, graph, thread_id, active_file):
    def select_thread(name):
        # Atomic replacement also works on Windows.
        temp = active_file.with_suffix(f".{uuid.uuid4().hex}.tmp")
        temp.write_text(name, encoding="utf-8")
        temp.replace(active_file)
        return configure_session(ctx.config, name)

    cfg = select_thread(thread_id)
    from rich.panel import Panel
    from rich.text import Text
    ctx.display.console.print(Panel(Text(f"{ctx.config.PROJECT_ROOT}\nChat {thread_id}   ·   /help"), title="◆  Harness Assistant", border_style="cyan"))
    state = await graph.aget_state(cfg)
    if state.values:
        print("Conversation restored. Use /history to read previous turns.")
        if state.next or state.values.get("paused"):
            print("Work is unfinished. Type /continue to resume or enter a new instruction.")

    prompt = None
    if sys.stdin.isatty() and sys.stdout.isatty():
        from prompt_toolkit import PromptSession
        from prompt_toolkit.key_binding import KeyBindings
        keys = KeyBindings()

        @keys.add("escape", "enter")
        def insert_newline(event):
            event.current_buffer.insert_text("\n")

        prompt = PromptSession(key_bindings=keys)

    while True:
        try:
            if prompt:
                line = (await prompt.prompt_async("You> ")).strip()
            else:
                line = input("\nYou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        command = line.lower()
        if command in {"/exit", "exit", "quit"}:
            return
        if command in {"/new", "clear"}:
            thread_id = str(uuid.uuid4())
            cfg = select_thread(thread_id)
            print(f"New chat {thread_id}")
            continue
        if command == "/help":
            print(CHAT_HELP + "\n/effort sets reasoning depth for this process")
            continue
        if command.split()[0] == "/effort":
            parts = command.split()
            if len(parts) == 2 and parts[1] in EFFORT_LEVELS:
                ctx.llm.reasoning_effort = parts[1]
            print(f"Effort: {ctx.llm.reasoning_effort}. Options: {', '.join(EFFORT_LEVELS)}")
            continue
        if command == "/tools":
            print(", ".join(ctx.registry.names()))
            continue
        state = await graph.aget_state(cfg)
        vals = state.values or {}
        history = vals.get("messages", [])
        if command == "/history":
            for msg in history:
                if msg["role"] in {"user", "assistant"} and msg.get("content"):
                    print(f"{msg['role'].capitalize()}> {msg['content']}")
            if not history:
                print("This chat is empty.")
            continue
        unfinished = bool(state.next or vals.get("paused"))
        if command == "/continue" or (unfinished and command == "continue"):
            if not unfinished:
                print("No unfinished turn.")
                continue
            payload = None if state.next else {**vals, "iteration": 0, "paused": False, "result": ""}
        else:
            messages = list(history)
            instructions = {"role": "system", "content": ORCHESTRATOR_PROMPT}
            if messages and messages[0]["role"] == "system":
                messages[0] = instructions
            else:
                messages.insert(0, instructions)
            # A redirected interrupted batch may already have produced side effects.
            # Pair outstanding calls before sending a different request to the model.
            if messages[-1].get("tool_calls"):
                for call in messages[-1]["tool_calls"]:
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": "Turn interrupted. Outcome unknown. Inspect current state before retrying."})
            messages.append({"role": "user", "content": line})
            payload = {"messages": messages, "task": line, "iteration": 0,
                       "done": False, "paused": False, "result": ""}
        try:
            result = await graph.ainvoke(payload, cfg)
            if result.get("paused"):
                print("Turn limit reached. Type /continue or give a new instruction.")
        except Exception as exc:
            print(f"Turn interrupted ({type(exc).__name__}): {exc}")
            print("Check your endpoint and model settings, then type /continue to retry.")


async def cmd_chat(args):
    config = load_config()
    active_file = config.CHECKPOINT_DB.parent / "active-chat"
    thread_id = getattr(args, "thread_id", None)
    if thread_id is None and active_file.exists():
        thread_id = active_file.read_text(encoding="utf-8").strip()
    ctx, _, mcp = await build_harness(config)
    ctx.interactive = True
    try:
        async with AsyncSqliteSaver.from_conn_string(str(config.CHECKPOINT_DB)) as saver:
            await chat_loop(ctx, build_graph(ctx, saver), thread_id or str(uuid.uuid4()), active_file)
    finally:
        await mcp.close()
        await ctx.llm.client.close()


async def cmd_resume(args):
    config = load_config()
    graph_config = configure_session(config, args.thread_id)
    ctx, registry, mcp = await build_harness(config)
    display = ctx.display
    try:
        async with AsyncSqliteSaver.from_conn_string(str(config.CHECKPOINT_DB)) as checkpointer:
            graph = build_graph(ctx, checkpointer)
            state = await graph.aget_state(graph_config)
            if not state or not state.values:
                print(f"No checkpoint found for thread {args.thread_id}")
                return
            vals = state.values
            print(f"Resuming thread {args.thread_id}")
            print(f"  Task: {vals.get('task', '')!r}")
            print(f"  Iteration: {vals.get('iteration', 0)}")
            print(f"  Done: {vals.get('done', False)}")
            if vals.get("done"):
                print("Task already done.")
                if vals.get("result"):
                    display.final_answer(vals["result"])
                return
            if state.next:
                continuation = None
            elif vals.get("paused"):
                continuation = {**vals, "paused": False, "iteration": 0, "result": ""}
            else:
                # Older runs could end at a limit just before their tools node.
                last = vals.get("messages", [])[-1:]
                if not last or not last[0].get("tool_calls"):
                    raise SystemExit("Checkpoint has no pending work and no final result.")
                graph_config = await graph.aupdate_state(
                    graph_config, {"iteration": 0, "paused": False, "done": False}, as_node="agent")
                graph_config["recursion_limit"] = 2 * config.max_steps + 5
                continuation = None
            result = await graph.ainvoke(continuation, graph_config)
            final = result.get("result", "") if isinstance(result, dict) else ""
            display.final_answer(final)
    finally:
        await mcp.close()
        await ctx.llm.client.close()

async def cmd_tools(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config)
    await mcp.close()
    await ctx.llm.client.close()
    print(f"\n{len(registry.names())} tools:\n")
    for t in registry.all():
        print(f"  • {t.name}: {(t.description or '')[:120]}")

async def cmd_plugins(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config)
    await mcp.close()
    await ctx.llm.client.close()
    plugins = ctx.loaded_plugins
    print(f"\n{len(plugins)} plugins:\n")
    for p in plugins:
        print(f"  • {p.get('name', '?')}: {p.get('description', '')}")

async def cmd_mcp(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config)
    await mcp.close()
    await ctx.llm.client.close()
    print(f"\n{len(mcp.loaded)} MCP servers:\n")
    for s in mcp.loaded:
        print(f"  • {s['name']}: {len(s['tools'])} tools")
        for t in s["tools"]:
            print(f"      - {t}")

async def cmd_config(args):
    config = load_config()
    print("\nHarness configuration:\n")
    for k, v in config.items():
        print(f"  {k}: {'***' if k == 'api_key' else v}")

def main():
    parser = argparse.ArgumentParser(description="Claude-Code-like LLM harness (LangGraph + LangChain + MCP + plugins)")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("run", help="Run a task")
    p.add_argument("task", help="The task to perform")
    p.add_argument("--thread-id", default=None, help="Assign a new thread ID")

    p = sub.add_parser("chat", help="Interactive chat mode")
    p.add_argument("--thread-id", help="Open a specific conversation or run")

    p = sub.add_parser("resume", help="Resume a previous run")
    p.add_argument("--thread-id", required=True, help="Thread ID from a previous run")

    p = sub.add_parser("tools", help="List tools")
    p = sub.add_parser("plugins", help="List plugins")
    p = sub.add_parser("mcp", help="List MCP servers")
    p = sub.add_parser("config", help="Show configuration")

    args = parser.parse_args()
    if not args.command:
        args.command = "chat"

    commands = {
        "run": cmd_run, "chat": cmd_chat, "resume": cmd_resume,
        "tools": cmd_tools, "plugins": cmd_plugins, "mcp": cmd_mcp, "config": cmd_config,
    }
    asyncio.run(commands[args.command](args))

if __name__ == "__main__":
    main()
