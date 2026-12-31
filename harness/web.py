"""Lightweight Starlette web dashboard & local HTTP/SSE API sharing the persistent runtime."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from .backup import create_backup
from .daemon import JarvisDaemon, TaskQueue
from .events import EventBus, EventSubscriptionManager, NotificationManager
from .resources import ResourceManager
from .scheduler import Scheduler
from .skills import SkillLibrary

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>JARVIS Personal Assistant</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff; --ok:#3fb950; --warn:#d29922; --err:#f85149; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); }
  header { padding:12px 20px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; background:var(--card); flex-wrap:wrap; gap:8px; }
  header h1 { margin:0; font-size:18px; letter-spacing:0.5px; }
  .pill { padding:3px 9px; border-radius:99px; font-size:12px; border:1px solid var(--border); }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(350px,1fr)); gap:14px; padding:16px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:14px; }
  .card h2 { margin:0 0 10px 0; font-size:14px; text-transform:uppercase; color:var(--accent); letter-spacing:0.6px; }
  input, textarea, select, button { background:#0d1117; color:var(--text); border:1px solid var(--border); border-radius:6px; padding:6px 9px; font-size:12px; }
  button { background:#21262d; cursor:pointer; }
  button:hover { border-color:var(--accent); }
  .row { display:flex; gap:8px; margin-bottom:8px; }
  .row input, .row textarea { flex:1; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { text-align:left; padding:5px 4px; border-bottom:1px solid var(--border); vertical-align:top; }
  .muted { color:var(--muted); font-size:12px; }
  .ok { color:var(--ok); } .err { color:var(--err); } .warn { color:var(--warn); }
  pre { white-space:pre-wrap; font-size:12px; background:#0d1117; padding:8px; border-radius:6px; max-height:220px; overflow:auto; }
</style>
</head>
<body>
<header>
  <h1>◆ JARVIS Runtime Dashboard v0.3</h1>
  <div id="health-bar" class="muted">Loading…</div>
</header>
<div class="grid">
  <div class="card">
    <h2>Chat / Submit Objective</h2>
    <div class="row">
      <input id="chat-input" placeholder="Ask JARVIS or enqueue an objective..."/>
      <button onclick="sendChat()">Send</button>
      <button onclick="enqueueTask()">Queue Task</button>
    </div>
    <pre id="chat-out">Ready.</pre>
  </div>

  <div class="card">
    <h2>Tasks & Controls</h2>
    <div id="tasks-box" class="muted">Loading…</div>
  </div>

  <div class="card">
    <h2>Schedules & Event Triggers</h2>
    <div class="row">
      <input id="sched-name" placeholder="Name"/>
      <select id="sched-kind"><option value="interval">interval (s)</option><option value="cron">cron</option><option value="once">once</option></select>
      <input id="sched-spec" placeholder="60 or 0 8 * * *"/>
    </div>
    <div class="row">
      <input id="sched-prompt" placeholder="Scheduled objective prompt"/>
      <button onclick="addSchedule()">Add</button>
    </div>
    <div id="sched-box" class="muted">Loading…</div>
    <div id="subs-box" class="muted" style="margin-top:8px;"></div>
  </div>

  <div class="card">
    <h2>Persistent Memory</h2>
    <div class="row">
      <input id="mem-q" placeholder="Search memories..."/>
      <button onclick="searchMemory()">Search</button>
    </div>
    <div class="row">
      <input id="mem-new" placeholder="Add fact / preference..."/>
      <select id="mem-cat"><option>semantic</option><option>episodic</option><option>procedural</option><option>prospective</option><option>environmental</option><option>working</option></select>
      <button onclick="saveMemory()">Save</button>
    </div>
    <div id="mem-box" class="muted">Loading…</div>
  </div>

  <div class="card">
    <h2>Recent Tool Executions & Artifacts</h2>
    <div id="exec-box" class="muted">Loading…</div>
  </div>

  <div class="card">
    <h2>Notifications, Devices & Telemetry</h2>
    <div class="row">
      <button onclick="markNotifRead()">Mark All Read</button>
      <button onclick="runBackup()">Backup Now</button>
    </div>
    <div id="notif-box" class="muted">Loading…</div>
    <div id="cap-box" class="muted" style="margin-top:8px;">Loading…</div>
  </div>
</div>
<script>
async function api(url, opts) { const r = await fetch(url, opts); return r.json(); }
async function refresh() {
  const [st, tasks, scheds, subs, execs, notifs, tools, skills] = await Promise.all([
    api('/api/status'), api('/api/tasks'), api('/api/schedules'), api('/api/events/subscriptions'),
    api('/api/executions'), api('/api/notifications'), api('/api/tools'), api('/api/skills')
  ]);
  const res = st.resources || {};
  const llm = st.llm || {};
  document.getElementById('health-bar').innerHTML =
    `<span class="pill">Profile: ${res.profile||'?'}</span> ` +
    `<span class="pill">RAM: ${res.mem_available_mb||'?'} MiB free (${res.mem_used_pct||'?'}%)</span> ` +
    `<span class="pill">RSS: ${res.process_rss_mb||'?'} MiB</span> ` +
    `<span class="pill">LLM Circuit: ${llm.circuit_state||'CLOSED'}</span> ` +
    `<span class="pill">Daemon: ${st.daemon?.running ? 'running' : 'in-process'}</span>`;

  const trows = (tasks.tasks||[]).slice(0,12).map(t =>
    `<tr><td>${t.id.slice(0,11)}</td><td><b>${t.status}</b></td><td>${t.title}</td>` +
    `<td>` +
    `<button onclick="taskAct('${t.id}','pause')">Pause</button> ` +
    `<button onclick="taskAct('${t.id}','resume')">Resume</button> ` +
    `<button onclick="taskAct('${t.id}','retry')">Retry</button> ` +
    `<button onclick="taskAct('${t.id}','cancel')">Cancel</button>` +
    `</td></tr>`).join('');
  document.getElementById('tasks-box').innerHTML = trows ? `<table><tr><th>ID</th><th>Status</th><th>Title</th><th>Actions</th></tr>${trows}</table>` : 'No tasks yet.';

  const srows = (scheds.schedules||[]).slice(0,8).map(s =>
    `<tr><td>${s.name}</td><td>${s.kind}:${s.spec}</td><td>${s.enabled?'on':'off'}</td>` +
    `<td><button onclick="delSched('${s.id}')">Disable</button></td></tr>`).join('');
  document.getElementById('sched-box').innerHTML = srows ? `<table><tr><th>Name</th><th>Spec</th><th>State</th><th></th></tr>${srows}</table>` : 'No schedules.';
  const subCount = (subs.subscriptions||[]).length;
  document.getElementById('subs-box').innerHTML = `Event subscriptions: <b>${subCount}</b>`;

  const erows = (execs.executions||[]).slice(0,10).map(e =>
    `<tr><td>${e.tool_name}</td><td><b>${e.status}</b></td><td>${Math.round(e.duration_ms||0)}ms</td><td>${(e.error||'').slice(0,40)}</td></tr>`).join('');
  document.getElementById('exec-box').innerHTML = erows ? `<table><tr><th>Tool</th><th>Status</th><th>Dur</th><th>Error</th></tr>${erows}</table>` : 'No tool executions recorded.';

  const nrows = (notifs.notifications||[]).slice(0,8).map(n =>
    `<div style="margin-bottom:6px;"><b>[${n.priority}] ${n.title}</b><div class="muted">${n.body}</div></div>`).join('');
  document.getElementById('notif-box').innerHTML = nrows || 'No notifications.';

  const llmStats = st.telemetry?.llm || {};
  document.getElementById('cap-box').innerHTML =
    `<div>Tools: <b>${(tools.tools||[]).length}</b> · Skills: <b>${(skills.skills||[]).length}</b> · Devices: <b>${(st.devices||[]).length}</b></div>` +
    `<div class="muted" style="margin-top:4px;">LLM calls (24h): ${llmStats.calls||0} · Tokens: ${llmStats.total_tokens||0} · Avg latency: ${Math.round(llmStats.avg_latency_ms||0)} ms</div>`;
}
async function sendChat() {
  const msg = document.getElementById('chat-input').value.trim(); if (!msg) return;
  document.getElementById('chat-out').textContent = 'Running...';
  const res = await api('/api/chat', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({message:msg})});
  document.getElementById('chat-out').textContent = res.reply || JSON.stringify(res, null, 2);
  refresh();
}
async function enqueueTask() {
  const title = document.getElementById('chat-input').value.trim(); if (!title) return;
  const res = await api('/api/tasks', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({title, prompt:title})});
  document.getElementById('chat-out').textContent = 'Queued: ' + JSON.stringify(res);
  refresh();
}
async function taskAct(id, op) { await api(`/api/tasks/${id}/${op}`, {method:'POST'}); refresh(); }
async function addSchedule() {
  const name = document.getElementById('sched-name').value.trim() || 'job';
  const kind = document.getElementById('sched-kind').value;
  const spec = document.getElementById('sched-spec').value.trim();
  const objective_prompt = document.getElementById('sched-prompt').value.trim();
  if (!spec || !objective_prompt) return;
  await api('/api/schedules', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name, kind, spec, objective_prompt})});
  refresh();
}
async function delSched(id) { await api('/api/schedules/'+id, {method:'DELETE'}); refresh(); }
async function searchMemory() {
  const q = document.getElementById('mem-q').value.trim();
  const data = await api('/api/memory?q=' + encodeURIComponent(q));
  document.getElementById('mem-box').innerHTML = (data.memories||[]).map(m =>
    `<div style="margin-bottom:5px;"><b>[${m.category}]</b> ${m.content} <span class="muted">(score=${m.score||'-'})</span></div>`).join('') || 'No matches.';
}
async function saveMemory() {
  const content = document.getElementById('mem-new').value.trim();
  const category = document.getElementById('mem-cat').value;
  if (!content) return;
  await api('/api/memory', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({content, category, source:'user_stated'})});
  document.getElementById('mem-new').value = '';
  searchMemory();
}
async function markNotifRead() { await api('/api/notifications/read', {method:'POST'}); refresh(); }
async function runBackup() {
  const res = await api('/api/backup', {method:'POST'});
  document.getElementById('chat-out').textContent = 'Backup: ' + JSON.stringify(res, null, 2);
}
refresh(); searchMemory(); setInterval(refresh, 5000);
</script>
</body>
</html>"""


def create_app(ctx: Any) -> Starlette:
    queue = TaskQueue(ctx.db)
    sched = Scheduler(ctx.db, default_timezone=ctx.config.get("timezone", "local"))
    notif = NotificationManager(ctx.db)
    resources = ctx.resources or ResourceManager(ctx.config, ctx.db)
    events = ctx.events or EventBus(ctx.db)
    skills_lib = SkillLibrary(ctx.db, ctx.config.PROJECT_ROOT)

    async def index(request: Request):
        return HTMLResponse(DASHBOARD_HTML)

    async def api_status(request: Request):
        snap = resources.snapshot()
        telem = ctx.telemetry.summary() if ctx.telemetry else {}
        daemon_status = JarvisDaemon.read_status(ctx.config.DAEMON_DIR)
        llm_metrics = ctx.llm.health_metrics() if hasattr(ctx.llm, "health_metrics") else {
            "model": ctx.llm.model, "base_url": ctx.llm.base_url, "healthy": ctx.llm.stats.healthy,
        }
        return JSONResponse({
            "status": "ok",
            "resources": snap,
            "telemetry": telem,
            "daemon": daemon_status,
            "llm": llm_metrics,
            "mcp": getattr(ctx, "mcp_loaded", []),
            "plugins": ctx.loaded_plugins,
            "devices": ctx.db.query("SELECT * FROM devices ORDER BY name"),
        })

    async def api_tasks(request: Request):
        if request.method == "POST":
            body = await request.json()
            title = str(body.get("title") or body.get("prompt") or "").strip()
            if not title:
                return JSONResponse({"error": "title is required"}, status_code=400)
            obj = queue.create_objective(
                title, body.get("description", ""), source="web",
                project_root=str(ctx.config.PROJECT_ROOT),
                criteria=body.get("criteria") or [],
            )
            task = queue.enqueue_task(
                title,
                objective_id=obj["id"],
                payload={"prompt": body.get("prompt") or title, "notify_on_complete": True,
                         "criteria": body.get("criteria") or []},
                priority=int(body.get("priority", 5)),
                kind=body.get("kind", "agent"),
                target_device=body.get("target_device", "local"),
                dedupe_key=body.get("dedupe_key", ""),
            )
            return JSONResponse({"objective": obj, "task": task}, status_code=201)
        status = request.query_params.get("status")
        return JSONResponse({"tasks": queue.list_tasks(status=status)})

    async def api_task_detail(request: Request):
        tid = request.path_params["task_id"]
        t = queue.get_task(tid)
        if not t:
            return JSONResponse({"error": "not found"}, status_code=404)
        deps = queue.dependencies_for(tid)
        execs = ctx.db.query("SELECT * FROM execution_records WHERE task_id=? ORDER BY started_at DESC", (tid,))
        return JSONResponse({"task": t, "dependencies": deps, "executions": execs})

    async def api_task_cancel(request: Request):
        tid = request.path_params["task_id"]
        daemon = getattr(ctx, "daemon", None)
        ok = await daemon.cancel_task(tid) if daemon is not None else queue.cancel(tid)
        return JSONResponse({"cancelled": ok, "task_id": tid})

    async def api_task_pause(request: Request):
        tid = request.path_params["task_id"]
        return JSONResponse({"paused": queue.pause(tid), "task_id": tid})

    async def api_task_resume(request: Request):
        tid = request.path_params["task_id"]
        return JSONResponse({"resumed": queue.resume(tid), "task_id": tid})

    async def api_task_retry(request: Request):
        tid = request.path_params["task_id"]
        return JSONResponse({"retrying": queue.retry(tid), "task_id": tid})

    async def api_executions(request: Request):
        rows = ctx.db.query("SELECT * FROM execution_records ORDER BY started_at DESC LIMIT 50")
        return JSONResponse({"executions": rows})

    async def api_event_subscriptions(request: Request):
        subs = EventSubscriptionManager(ctx.db)
        if request.method == "POST":
            body = await request.json()
            rec = subs.add(
                body["name"], body["event_type"], body["objective_prompt"],
                source=body.get("source", "*"), filter_spec=body.get("filter") or {},
            )
            return JSONResponse({"subscription": rec}, status_code=201)
        return JSONResponse({"subscriptions": subs.list()})

    async def api_schedules(request: Request):
        if request.method == "POST":
            body = await request.json()
            rec = sched.add(
                body["name"], body["kind"], str(body["spec"]), body["objective_prompt"],
                timezone=body.get("timezone"), missed_policy=body.get("missed_policy", "run_once"),
            )
            return JSONResponse({"schedule": rec}, status_code=201)
        return JSONResponse({"schedules": sched.list()})

    async def api_schedule_delete(request: Request):
        sid = request.path_params["schedule_id"]
        return JSONResponse({"cancelled": sched.cancel(sid), "schedule_id": sid})

    async def api_memory(request: Request):
        if request.method == "POST":
            body = await request.json()
            res = ctx.memory.remember(
                body["content"],
                category=body.get("category", "semantic"),
                scope=body.get("scope", "global"),
                project_id=str(ctx.config.PROJECT_ROOT) if body.get("scope") == "project" else "",
                source=body.get("source", "user_stated"),
                importance=float(body.get("importance", 0.7)),
                entities=body.get("entities") or [],
            )
            return JSONResponse(res, status_code=201)
        q = request.query_params.get("q", "").strip()
        cat = request.query_params.get("category") or None
        if q:
            items = ctx.memory.retrieve(q, category=cat, limit=25)
        else:
            items = ctx.memory.inspect(category=cat, limit=50)
        return JSONResponse({"memories": items})

    async def api_memory_delete(request: Request):
        mid = request.path_params["memory_id"]
        return JSONResponse(ctx.memory.forget(memory_id=mid))

    async def api_tools(request: Request):
        return JSONResponse({"tools": [m.to_dict() for m in ctx.registry.all_metadata()]})

    async def api_skills(request: Request):
        return JSONResponse({"skills": skills_lib.list()})

    async def api_notifications(request: Request):
        unread = request.query_params.get("unread") == "1"
        return JSONResponse({"notifications": notif.list(unread_only=unread)})

    async def api_notifications_read(request: Request):
        return JSONResponse({"marked": notif.mark_read()})

    async def api_conversations(request: Request):
        rows = ctx.db.query("SELECT * FROM conversations ORDER BY updated_at DESC LIMIT 50")
        return JSONResponse({"conversations": rows})

    async def api_backup(request: Request):
        out = Path(ctx.config.CHECKPOINT_DB).parent / "backups" / f"backup-{int(time.time())}"
        return JSONResponse(create_backup(ctx.config, out))

    async def api_chat(request: Request):
        from .agents import ORCHESTRATOR_PROMPT
        from .cli import configure_session
        from .graph import build_graph
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        body = await request.json()
        msg = str(body.get("message", "")).strip()
        if not msg:
            return JSONResponse({"error": "message is required"}, status_code=400)
        thread_id = str(body.get("thread_id") or "web-default")
        cfg = configure_session(ctx.config, thread_id)
        async with AsyncSqliteSaver.from_conn_string(str(ctx.config.CHECKPOINT_DB)) as cp:
            graph = build_graph(ctx, cp)
            existing = await graph.aget_state(cfg)
            history = list((existing.values or {}).get("messages", []))
            if not history:
                history = [{"role": "system", "content": ORCHESTRATOR_PROMPT}]
            history.append({"role": "user", "content": msg})
            res = await graph.ainvoke(
                {"messages": history, "task": msg, "iteration": 0, "done": False, "paused": False, "result": "",
                 "route": "", "recalled_memory": ""},
                cfg,
            )
        reply = res.get("result", "")
        now = time.time()
        ctx.db.execute(
            "INSERT OR REPLACE INTO conversations(thread_id, title, source, project_root, last_message, created_at, updated_at) "
            "VALUES (?, ?, 'web', ?, ?, COALESCE((SELECT created_at FROM conversations WHERE thread_id=?), ?), ?)",
            (thread_id, msg[:80], str(ctx.config.PROJECT_ROOT), reply[:200], thread_id, now, now),
        )
        return JSONResponse({
            "thread_id": thread_id,
            "reply": reply,
            "done": res.get("done", True),
            "objective_status": res.get("objective_status", ""),
            "verification": res.get("verification", {}),
        })

    async def api_webhook(request: Request):
        topic = request.path_params["topic"]
        try:
            payload = await request.json()
        except Exception:
            payload = {"raw": (await request.body()).decode("utf-8", errors="replace")}
        accepted = await events.emit(
            "webhook", f"webhook.{topic}", payload,
            dedupe_key=f"wh:{topic}:{hash(json.dumps(payload, sort_keys=True))}",
        )
        return JSONResponse({"accepted": accepted, "topic": topic})

    async def api_events_stream(request: Request):
        q = notif.subscribe()

        async def gen():
            try:
                yield f"data: {json.dumps({'type': 'connected', 'ts': time.time()})}\n\n"
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"data: {json.dumps({'type': 'notification', 'data': item})}\n\n"
                    except asyncio.TimeoutError:
                        yield f"data: {json.dumps({'type': 'heartbeat', 'ts': time.time()})}\n\n"
            finally:
                notif.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/api/status", api_status, methods=["GET"]),
        Route("/api/tasks", api_tasks, methods=["GET", "POST"]),
        Route("/api/tasks/{task_id}", api_task_detail, methods=["GET"]),
        Route("/api/tasks/{task_id}/cancel", api_task_cancel, methods=["POST"]),
        Route("/api/tasks/{task_id}/pause", api_task_pause, methods=["POST"]),
        Route("/api/tasks/{task_id}/resume", api_task_resume, methods=["POST"]),
        Route("/api/tasks/{task_id}/retry", api_task_retry, methods=["POST"]),
        Route("/api/executions", api_executions, methods=["GET"]),
        Route("/api/events/subscriptions", api_event_subscriptions, methods=["GET", "POST"]),
        Route("/api/schedules", api_schedules, methods=["GET", "POST"]),
        Route("/api/schedules/{schedule_id}", api_schedule_delete, methods=["DELETE"]),
        Route("/api/memory", api_memory, methods=["GET", "POST"]),
        Route("/api/memory/{memory_id}", api_memory_delete, methods=["DELETE"]),
        Route("/api/tools", api_tools, methods=["GET"]),
        Route("/api/skills", api_skills, methods=["GET"]),
        Route("/api/notifications", api_notifications, methods=["GET"]),
        Route("/api/notifications/read", api_notifications_read, methods=["POST"]),
        Route("/api/conversations", api_conversations, methods=["GET"]),
        Route("/api/backup", api_backup, methods=["POST"]),
        Route("/api/chat", api_chat, methods=["POST"]),
        Route("/api/webhook/{topic}", api_webhook, methods=["POST"]),
        Route("/api/events/stream", api_events_stream, methods=["GET"]),
    ]
    return Starlette(routes=routes)
