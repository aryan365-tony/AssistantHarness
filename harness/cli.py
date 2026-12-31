"""CLI entry point: JARVIS runtime, daemon, desktop-worker, tasks, schedules, memory, backup, web."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from .agents import ORCHESTRATOR_PROMPT, make_spawn_agent_tool, run_sub_agent
from .backup import create_backup, restore_backup, verify_backup
from .config import EFFORT_LEVELS, load_config
from .ctx import HarnessContext
from .daemon import JarvisDaemon, TaskQueue
from .db import RuntimeDB
from .desktop_worker import DesktopWorkerClient, DesktopWorkerServer, default_desktop_socket
from .display import Display
from .events import EventBus, EventSubscriptionManager, NotificationManager, make_event_tools
from .graph import build_graph
from .llm import LLMClient
from .mcp_client import MCPManager
from .memory import MemoryStore, make_memory_tools
from .nl_control import make_runtime_control_tool
from .plugins import load_created_tools, load_plugins
from .remote import RemoteDeviceManager, make_remote_tools
from .resources import ResourceManager
from .scheduler import Scheduler, make_scheduler_tools
from .skills import SkillLibrary, make_skill_tools
from .telemetry import TelemetryManager
from .tools.browser import find_chromium_executable, make_browser_tools
from .tools.desktop_tools import register_desktop
from .tools.filesystem import make_filesystem_tools
from .tools.meta_tool import make_manage_tool_lifecycle, make_meta_tool
from .tools.registry import ToolRegistry, make_discovery_tools
from .tools.search import make_search_tools
from .tools.sysinfo import inspect_system, make_sysinfo_tool
from .tools.terminal import make_terminal_tools
from .tools.todo import make_todo_tool


async def build_harness(config, *, load_mcp: bool = True, load_desktop: bool = True):
    db = RuntimeDB(config.RUNTIME_DB)
    telemetry = TelemetryManager(db, Path(config.CHECKPOINT_DB).parent / "traces")
    display = Display(config.show_reasoning, config.stream_reasoning)
    llm = LLMClient(
        config.base_url, config.model, config.api_key,
        config.max_tokens, config.temperature,
        timeout=config.llm_timeout, max_retries=config.llm_max_retries,
        capabilities=config.get("llm_capabilities"),
        fallback_providers=config.get("fallback_providers"),
        role_models=config.get("role_models"),
        telemetry=telemetry,
    )
    llm.thinking_budget = config.thinking_budget
    llm.reasoning_effort = config.reasoning_effort

    registry = ToolRegistry()
    ctx = HarnessContext(config, llm, display, registry)
    ctx.db = db
    ctx.telemetry = telemetry
    ctx.memory = MemoryStore(db, retention_days=config.get("memory_retention_days", 365))
    ctx.resources = ResourceManager(config, db)
    ctx.events = EventBus(db)

    term_mgr, term_tools = make_terminal_tools(
        config.PROJECT_ROOT, config.terminal_timeout, 50_000_000, db=db
    )
    ctx.terminal = term_mgr
    for t in term_tools:
        registry.register(t)
    for t in make_filesystem_tools(config.PROJECT_ROOT, config.max_tool_output_chars):
        registry.register(t)
    for t in make_search_tools(ctx):
        registry.register(t)
    registry.register(make_meta_tool(ctx))
    registry.register(make_manage_tool_lifecycle(ctx))
    registry.register(make_todo_tool(ctx))
    registry.register(make_spawn_agent_tool(ctx))
    registry.register(make_sysinfo_tool())
    registry.register(make_runtime_control_tool(ctx))
    for t in make_discovery_tools(registry):
        registry.register(t)
    for t in make_memory_tools(ctx):
        registry.register(t)
    for t in make_scheduler_tools(ctx):
        registry.register(t)
    for t in make_event_tools(ctx):
        registry.register(t)
    for t in make_skill_tools(ctx):
        registry.register(t)

    browser_mgr, browser_tools = make_browser_tools(ctx)
    ctx.browser = browser_mgr
    for t in browser_tools:
        registry.register(t)
    for t in make_remote_tools(ctx):
        registry.register(t)

    if load_desktop:
        ctx.desktop = register_desktop(ctx)
    ctx.loaded_plugins = load_plugins(ctx)
    mcp = MCPManager(config, registry)
    if load_mcp:
        await mcp.load()
    ctx.mcp_loaded = mcp.loaded
    load_created_tools(ctx)

    async def sub_agent_fn(role, task):
        return await run_sub_agent(role, task, ctx)

    ctx.set_sub_agent(sub_agent_fn)
    return ctx, registry, mcp


def configure_session(config, thread_id):
    digest = hashlib.sha256(thread_id.encode()).hexdigest()
    config.STATE_FILE = config.CHECKPOINT_DB.parent / "sessions" / digest / "todos.json"
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 2 * config.max_steps + 5}


def _index_conversation(ctx, thread_id: str, title: str, reply: str, source: str = "cli") -> None:
    if ctx.db is None:
        return
    now = time.time()
    ctx.db.execute(
        "INSERT OR REPLACE INTO conversations(thread_id, title, source, project_root, last_message, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, COALESCE((SELECT created_at FROM conversations WHERE thread_id=?), ?), ?)",
        (thread_id, title[:100], source, str(ctx.config.PROJECT_ROOT), reply[:240], thread_id, now, now),
    )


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
            _index_conversation(ctx, thread_id, args.task, final, source="run")
            display.final_answer(final)
            print(f"\nThread ID: {thread_id}  (resume with: harness resume --thread-id {thread_id})")
    finally:
        await mcp.close()
        await ctx.close()


CHAT_HELP = """/new starts a separate conversation    /history shows this conversation
/continue resumes unfinished work     /tools lists available actions
/status shows health & notifications  /exit saves and closes chat"""


async def chat_loop(ctx, graph, thread_id, active_file):
    def select_thread(name):
        temp = active_file.with_suffix(f".{uuid.uuid4().hex}.tmp")
        temp.write_text(name, encoding="utf-8")
        temp.replace(active_file)
        return configure_session(ctx.config, name)

    cfg = select_thread(thread_id)
    from rich.panel import Panel
    from rich.text import Text
    ctx.display.console.print(Panel(Text(f"{ctx.config.PROJECT_ROOT}\nChat {thread_id}   ·   /help"),
                                    title="◆  JARVIS Assistant", border_style="cyan"))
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
        if command == "/status":
            snap = ctx.resources.snapshot()
            unread = NotificationManager(ctx.db).list(unread_only=True, limit=5)
            print(json.dumps({"resources": snap, "unread_notifications": len(unread)}, indent=2))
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
            if messages[-1].get("tool_calls"):
                for call in messages[-1]["tool_calls"]:
                    messages.append({
                        "role": "tool", "tool_call_id": call["id"],
                        "content": "Turn interrupted. Outcome unknown. Inspect current state before retrying.",
                    })
            messages.append({"role": "user", "content": line})
            payload = {
                "messages": messages, "task": line, "iteration": 0,
                "done": False, "paused": False, "result": "",
                "route": "", "recalled_memory": "",
            }
        try:
            result = await graph.ainvoke(payload, cfg)
            _index_conversation(ctx, thread_id, line, result.get("result", ""), source="chat")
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
        await ctx.close()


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
                last = vals.get("messages", [])[-1:]
                if not last or not last[0].get("tool_calls"):
                    raise SystemExit("Checkpoint has no pending work and no final result.")
                graph_config = await graph.aupdate_state(
                    graph_config, {"iteration": 0, "paused": False, "done": False}, as_node="agent"
                )
                graph_config["recursion_limit"] = 2 * config.max_steps + 5
                continuation = None
            result = await graph.ainvoke(continuation, graph_config)
            final = result.get("result", "") if isinstance(result, dict) else ""
            display.final_answer(final)
    finally:
        await mcp.close()
        await ctx.close()


async def cmd_tools(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config)
    await mcp.close()
    await ctx.close()
    print(f"\n{len(registry.names())} tools:\n")
    for t in registry.all():
        meta = registry.metadata_for(t.name)
        cat = meta.category if meta else "general"
        print(f"  • {t.name} [{cat}]: {(t.description or '')[:110]}")


async def cmd_plugins(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config)
    await mcp.close()
    await ctx.close()
    plugins = ctx.loaded_plugins
    print(f"\n{len(plugins)} plugins:\n")
    for p in plugins:
        print(f"  • {p.get('name', '?')}: {p.get('description', '')}")


async def cmd_mcp(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config)
    await mcp.close()
    await ctx.close()
    print(f"\n{len(mcp.loaded)} MCP servers:\n")
    for s in mcp.loaded:
        h = mcp.health.get(s["name"], {}).get("status", "unknown")
        print(f"  • {s['name']} ({h}): {len(s['tools'])} tools")
        for t in s["tools"]:
            print(f"      - {t}")


async def cmd_config(args):
    config = load_config()
    print("\nHarness configuration:\n")
    for k, v in config.items():
        print(f"  {k}: {'***' if k == 'api_key' else v}")


async def cmd_skills(args):
    config = load_config()
    db = RuntimeDB(config.RUNTIME_DB)
    try:
        lib = SkillLibrary(db, config.PROJECT_ROOT)
        items = lib.list()
        print(json.dumps({"skills": items}, indent=2))
    finally:
        db.close()


async def cmd_doctor(args):
    config = load_config()
    ctx, registry, mcp = await build_harness(config, load_mcp=False, load_desktop=False)
    try:
        caps = await ctx.llm.probe_capabilities(timeout=5.0)
        sys_info = inspect_system("all")
        sock = default_desktop_socket(config.DAEMON_DIR)
        dclient = DesktopWorkerClient(sock)
        desktop_worker_alive = dclient.is_available()
        desktop_caps = dclient.capabilities() if desktop_worker_alive else {"available": False, "socket": str(sock)}
        db_ok = ctx.db.query_one("PRAGMA integrity_check")
        report = {
            "version": "0.3.0",
            "profile": config.deployment_profile,
            "runtime_db": {"path": str(config.RUNTIME_DB), "integrity": db_ok},
            "checkpoint_db": str(config.CHECKPOINT_DB),
            "llm_endpoint": caps["health"],
            "llm_capabilities": {"embeddings": caps["embeddings"], "vision": caps["vision"], "tools": ctx.llm.capabilities.tools},
            "daemon": JarvisDaemon.read_status(config.DAEMON_DIR),
            "desktop_worker": desktop_caps,
            "browser_chromium": find_chromium_executable() or "playwright_managed",
            "tmux": bool(shutil.which("tmux")),
            "tools_count": len(registry.names()),
            "skills_count": len(SkillLibrary(ctx.db, config.PROJECT_ROOT).list()),
            "system": sys_info,
        }
        print(json.dumps(report, indent=2))
    finally:
        await mcp.close()
        await ctx.close()


async def cmd_desktop_worker(args):
    config = load_config()
    sock = Path(args.socket) if args.socket else default_desktop_socket(config.DAEMON_DIR)
    cap_dir = Path(args.capture_dir) if getattr(args, "capture_dir", None) else (Path(config.CHECKPOINT_DB).parent / "desktop")
    cap_dir.mkdir(parents=True, exist_ok=True)
    # Check if current python has PyGObject Atspi; if not and /usr/bin/python3 does, re-exec with it
    try:
        import gi
        gi.require_version("Atspi", "2.0")
    except Exception:
        sys_py = "/usr/bin/python3"
        if sys.executable != sys_py and Path(sys_py).exists():
            env = {**os.environ, "PYTHONPATH": str(config.EXTENSION_ROOT)}
            os.execve(sys_py, [sys_py, "-m", "harness", "desktop-worker", "--socket", str(sock), "--capture-dir", str(cap_dir)], env)
    srv = DesktopWorkerServer(sock, cap_dir, vision=config.desktop_vision)
    print(f"JARVIS desktop-worker listening on {sock}", flush=True)
    srv.serve_forever()


async def cmd_daemon(args):
    config = load_config()
    act = args.daemon_action
    if act == "status":
        print(json.dumps(JarvisDaemon.read_status(config.DAEMON_DIR), indent=2))
        return
    if act == "stop":
        st = JarvisDaemon.read_status(config.DAEMON_DIR)
        if not st.get("running") or not st.get("pid"):
            print("JARVIS daemon is not running.")
            return
        os.kill(int(st["pid"]), signal.SIGTERM)
        print(f"Sent SIGTERM to JARVIS daemon PID {st['pid']}.")
        return
    if act == "start":
        if not args.foreground:
            st = JarvisDaemon.read_status(config.DAEMON_DIR)
            if st.get("running"):
                print(f"JARVIS daemon already running (PID {st['pid']}).")
                return
            cmd = [sys.executable, "-m", "harness", "daemon", "start", "--foreground", "--tick", str(args.tick)]
            if args.web:
                cmd.append("--web")
            log_path = Path(config.DAEMON_DIR) / "daemon.stdout.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "ab") as lf:
                proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
            print(f"Started JARVIS daemon in background (PID {proc.pid}). Logs: {log_path}")
            return

        ctx, _, mcp = await build_harness(config)
        daemon = JarvisDaemon(ctx)
        ctx.daemon = daemon
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, daemon.request_stop)
            except NotImplementedError:
                pass
        web_task = None
        if args.web:
            import uvicorn
            from .web import create_app
            app = create_app(ctx)
            uv_cfg = uvicorn.Config(app, host=config.daemon_host, port=int(config.daemon_port), log_level="warning")
            server = uvicorn.Server(uv_cfg)

            async def _run_web():
                await server.serve()

            web_task = asyncio.create_task(_run_web())
        try:
            await daemon.run_forever(tick_seconds=args.tick)
        finally:
            if web_task is not None:
                web_task.cancel()
            await mcp.close()
            await ctx.close()


async def cmd_tasks(args):
    config = load_config()
    db = RuntimeDB(config.RUNTIME_DB)
    q = TaskQueue(db)
    try:
        act = args.tasks_action
        if act == "list":
            print(json.dumps({"tasks": q.list_tasks(status=args.status)}, indent=2))
        elif act == "inspect":
            t = q.get_task(args.task_id)
            deps = q.dependencies_for(args.task_id) if t else []
            execs = db.query("SELECT * FROM execution_records WHERE task_id=?", (args.task_id,)) if t else []
            print(json.dumps({"task": t, "dependencies": deps, "executions": execs}, indent=2))
        elif act == "cancel":
            print(json.dumps({"cancelled": q.cancel(args.task_id), "task_id": args.task_id}))
        elif act == "pause":
            print(json.dumps({"paused": q.pause(args.task_id), "task_id": args.task_id}))
        elif act == "resume":
            print(json.dumps({"resumed": q.resume(args.task_id), "task_id": args.task_id}))
        elif act == "retry":
            print(json.dumps({"retrying": q.retry(args.task_id), "task_id": args.task_id}))
        elif act == "add":
            obj = q.create_objective(args.title, source="cli", project_root=str(config.PROJECT_ROOT))
            t = q.enqueue_task(args.title, objective_id=obj["id"], payload={"prompt": args.title},
                               target_device=args.device or "local")
            print(json.dumps({"objective": obj, "task": t}, indent=2))
    finally:
        db.close()


async def cmd_schedule(args):
    config = load_config()
    db = RuntimeDB(config.RUNTIME_DB)
    sched = Scheduler(db, default_timezone=config.get("timezone", "local"))
    try:
        act = args.schedule_action
        if act == "list":
            print(json.dumps({"schedules": sched.list()}, indent=2))
        elif act == "add":
            rec = sched.add(args.name, args.kind, args.spec, args.prompt, timezone=args.timezone)
            print(json.dumps(rec, indent=2))
        elif act == "cancel":
            print(json.dumps({"cancelled": sched.cancel(args.schedule_id)}))
    finally:
        db.close()


async def cmd_events(args):
    config = load_config()
    db = RuntimeDB(config.RUNTIME_DB)
    subs = EventSubscriptionManager(db)
    try:
        act = args.events_action
        if act == "list":
            print(json.dumps({"subscriptions": subs.list(),
                              "recent_events": db.query("SELECT * FROM events_log ORDER BY created_at DESC LIMIT 20")}, indent=2))
        elif act == "subscribe":
            rec = subs.add(args.name, args.event_type, args.prompt, source=args.source)
            print(json.dumps(rec, indent=2))
    finally:
        db.close()


async def cmd_memory(args):
    config = load_config()
    db = RuntimeDB(config.RUNTIME_DB)
    mem = MemoryStore(db, retention_days=config.get("memory_retention_days", 365))
    try:
        act = args.memory_action
        if act == "search":
            print(json.dumps({"memories": mem.retrieve(args.query, category=args.category, limit=args.limit)}, indent=2))
        elif act == "inspect":
            print(json.dumps({"memories": mem.inspect(category=args.category, limit=args.limit)}, indent=2))
        elif act == "export":
            out = mem.export(out_path=args.out, fmt=args.format)
            if not args.out:
                print(out)
            else:
                print(f"Exported memories to {args.out}")
        elif act == "forget":
            print(json.dumps(mem.forget(memory_id=args.id, query=args.query)))
    finally:
        db.close()


async def cmd_backup(args):
    config = load_config()
    act = args.backup_action
    if act == "create":
        out = Path(args.out) if args.out else (Path(config.CHECKPOINT_DB).parent / "backups" / f"backup-{int(time.time())}")
        print(json.dumps(create_backup(config, out), indent=2))
    elif act == "verify":
        print(json.dumps(verify_backup(args.dir), indent=2))
    elif act == "restore":
        print(json.dumps(restore_backup(args.dir, args.target), indent=2))


async def cmd_web(args):
    import uvicorn
    from .web import create_app

    config = load_config()
    ctx, _, mcp = await build_harness(config)
    app = create_app(ctx)
    uv_cfg = uvicorn.Config(
        app,
        host=args.host or config.daemon_host,
        port=int(args.port or config.daemon_port),
        log_level="info",
    )
    server = uvicorn.Server(uv_cfg)
    try:
        await server.serve()
    finally:
        await mcp.close()
        await ctx.close()


async def cmd_remote(args):
    config = load_config()
    db = RuntimeDB(config.RUNTIME_DB)
    mgr = RemoteDeviceManager(db)
    try:
        act = args.remote_action
        if act == "list":
            print(json.dumps({"devices": mgr.list()}, indent=2))
        elif act == "add":
            dev = mgr.register(args.id, args.name, platform=args.platform,
                               transport=args.transport, endpoint=args.endpoint,
                               capabilities=args.capabilities or [])
            print(json.dumps(dev, indent=2))
        elif act == "check":
            print(json.dumps(await mgr.check_health(args.id), indent=2))
    finally:
        db.close()


async def cmd_benchmark(args):
    from benchmarks.suite import run_benchmark_suite
    res = await run_benchmark_suite(suite=args.suite, output_path=args.out)
    print(json.dumps(res["summary"], indent=2))


def main():
    parser = argparse.ArgumentParser(description="JARVIS persistent LLM harness v0.3")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("run", help="Run a task")
    p.add_argument("task", help="The task to perform")
    p.add_argument("--thread-id", default=None, help="Assign a new thread ID")

    p = sub.add_parser("chat", help="Interactive chat mode")
    p.add_argument("--thread-id", help="Open a specific conversation or run")

    p = sub.add_parser("resume", help="Resume a previous run")
    p.add_argument("--thread-id", required=True, help="Thread ID from a previous run")

    p_tools = sub.add_parser("tools", help="List tools")
    p_tools.add_argument("tools_action", nargs="?", default="list", choices=["list"])

    p_skills = sub.add_parser("skills", help="List skills")
    p_skills.add_argument("skills_action", nargs="?", default="list", choices=["list"])

    sub.add_parser("plugins", help="List plugins")
    sub.add_parser("mcp", help="List MCP servers")
    sub.add_parser("config", help="Show configuration")
    sub.add_parser("doctor", help="Run comprehensive system and endpoint diagnostics")

    p_dw = sub.add_parser("desktop-worker", help="Run graphical-session AT-SPI/X11/Wayland IPC worker")
    p_dw.add_argument("--socket", default=None)
    p_dw.add_argument("--capture-dir", default=None)

    p_d = sub.add_parser("daemon", help="Manage persistent JARVIS daemon")
    d_sub = p_d.add_subparsers(dest="daemon_action", required=True)
    d_start = d_sub.add_parser("start")
    d_start.add_argument("--foreground", action="store_true")
    d_start.add_argument("--web", action="store_true")
    d_start.add_argument("--tick", type=float, default=1.0)
    d_sub.add_parser("stop")
    d_sub.add_parser("status")

    p_t = sub.add_parser("tasks", help="Manage durable tasks")
    t_sub = p_t.add_subparsers(dest="tasks_action", required=True)
    t_list = t_sub.add_parser("list")
    t_list.add_argument("--status", default=None)
    t_insp = t_sub.add_parser("inspect")
    t_insp.add_argument("task_id")
    t_can = t_sub.add_parser("cancel")
    t_can.add_argument("task_id")
    t_pau = t_sub.add_parser("pause")
    t_pau.add_argument("task_id")
    t_res = t_sub.add_parser("resume")
    t_res.add_argument("task_id")
    t_ret = t_sub.add_parser("retry")
    t_ret.add_argument("task_id")
    t_add = t_sub.add_parser("add")
    t_add.add_argument("title")
    t_add.add_argument("--device", default="local")

    p_s = sub.add_parser("schedule", help="Manage durable schedules")
    s_sub = p_s.add_subparsers(dest="schedule_action", required=True)
    s_sub.add_parser("list")
    s_add = s_sub.add_parser("add")
    s_add.add_argument("--name", required=True)
    s_add.add_argument("--kind", required=True, choices=["once", "interval", "cron", "condition"])
    s_add.add_argument("--spec", required=True)
    s_add.add_argument("--prompt", required=True)
    s_add.add_argument("--timezone", default="local")
    s_can = s_sub.add_parser("cancel")
    s_can.add_argument("schedule_id")

    p_e = sub.add_parser("events", help="Manage event triggers and logs")
    e_sub = p_e.add_subparsers(dest="events_action", required=True)
    e_sub.add_parser("list")
    e_sub_add = e_sub.add_parser("subscribe")
    e_sub_add.add_argument("--name", required=True)
    e_sub_add.add_argument("--event-type", required=True)
    e_sub_add.add_argument("--prompt", required=True)
    e_sub_add.add_argument("--source", default="*")

    p_m = sub.add_parser("memory", help="Search, inspect, export, or forget memories")
    m_sub = p_m.add_subparsers(dest="memory_action", required=True)
    m_srch = m_sub.add_parser("search")
    m_srch.add_argument("query")
    m_srch.add_argument("--category", default=None)
    m_srch.add_argument("--limit", type=int, default=10)
    m_insp = m_sub.add_parser("inspect")
    m_insp.add_argument("--category", default=None)
    m_insp.add_argument("--limit", type=int, default=50)
    m_exp = m_sub.add_parser("export")
    m_exp.add_argument("--out", default=None)
    m_exp.add_argument("--format", default="json", choices=["json", "markdown"])
    m_fgt = m_sub.add_parser("forget")
    m_fgt.add_argument("--id", default=None)
    m_fgt.add_argument("--query", default=None)

    p_bk = sub.add_parser("backup", help="Backup, verify, and restore JARVIS state")
    bk_sub = p_bk.add_subparsers(dest="backup_action", required=True)
    bk_c = bk_sub.add_parser("create")
    bk_c.add_argument("--out", default=None)
    bk_v = bk_sub.add_parser("verify")
    bk_v.add_argument("--dir", required=True)
    bk_r = bk_sub.add_parser("restore")
    bk_r.add_argument("--dir", required=True)
    bk_r.add_argument("--target", required=True)

    p_w = sub.add_parser("web", help="Run local web dashboard & HTTP/SSE API")
    p_w.add_argument("--host", default=None)
    p_w.add_argument("--port", type=int, default=None)

    p_r = sub.add_parser("remote", help="Manage remote execution nodes")
    r_sub = p_r.add_subparsers(dest="remote_action", required=True)
    r_sub.add_parser("list")
    r_add = r_sub.add_parser("add")
    r_add.add_argument("--id", required=True)
    r_add.add_argument("--name", required=True)
    r_add.add_argument("--platform", default="linux")
    r_add.add_argument("--transport", default="http", choices=["http", "ssh", "local"])
    r_add.add_argument("--endpoint", required=True)
    r_add.add_argument("--capabilities", nargs="*", default=[])
    r_chk = r_sub.add_parser("check")
    r_chk.add_argument("id")

    p_b = sub.add_parser("benchmark", help="Run deterministic benchmark suite")
    p_b.add_argument("--suite", default="all")
    p_b.add_argument("--out", default="reports/benchmark_results.json")

    args = parser.parse_args()
    if not args.command:
        args.command = "chat"

    commands = {
        "run": cmd_run,
        "chat": cmd_chat,
        "resume": cmd_resume,
        "tools": cmd_tools,
        "skills": cmd_skills,
        "plugins": cmd_plugins,
        "mcp": cmd_mcp,
        "config": cmd_config,
        "doctor": cmd_doctor,
        "desktop-worker": cmd_desktop_worker,
        "daemon": cmd_daemon,
        "tasks": cmd_tasks,
        "schedule": cmd_schedule,
        "events": cmd_events,
        "memory": cmd_memory,
        "backup": cmd_backup,
        "web": cmd_web,
        "remote": cmd_remote,
        "benchmark": cmd_benchmark,
    }
    asyncio.run(commands[args.command](args))


if __name__ == "__main__":
    main()
