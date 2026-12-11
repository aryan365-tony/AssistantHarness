# JARVIS System Architecture

```mermaid
flowchart TB
  subgraph INTERACTION["Interaction Layer"]
    CLI["CLI (harness/cli.py)"]
    WEB["Web Dashboard & SSE API (harness/web.py)"]
    VOICE["Voice Pipeline (harness/voice.py)"]
    NOTIF["Notifications (harness/events.py)"]
  end

  subgraph RUNTIME["Persistent Runtime"]
    DAEMON["JarvisDaemon (harness/daemon.py)"]
    QUEUE["TaskQueue 11-State Machine"]
    SCHED["Scheduler (harness/scheduler.py)"]
    EVENTS["EventBus & Watchers (harness/events.py)"]
    RES["ResourceManager (harness/resources.py)"]
  end

  subgraph INTELLIGENCE["Intelligence Layer"]
    LLM["LLMClient + Retries/Fallback (harness/llm.py)"]
    ORCH["Adaptive Router & Verifier (harness/orchestrator.py)"]
    GRAPH["LangGraph Loop (harness/graph.py)"]
    AGENTS["12 Specialist Sub-Agents (harness/agents.py)"]
    CTX["Window + Compaction + Ledger (harness/context.py)"]
  end

  subgraph MEMORY["Memory Layer (harness/memory.py)"]
    MEM["6-Category MemoryStore: working, episodic, semantic, procedural, prospective, environmental"]
  end

  subgraph CAPABILITY["Capability Layer"]
    REG["ToolRegistry + Discovery (harness/tools/registry.py)"]
    META["Meta-Tool + Versioning (harness/tools/meta_tool.py)"]
    SKILLS["SkillLibrary (harness/skills.py)"]
    TERM["Async Terminal + PTY + Jobs (harness/tools/terminal.py)"]
    DESK["AT-SPI / UIA / Vision (harness/tools/desktop*.py)"]
    BROW["Playwright Browser (harness/tools/browser.py)"]
    MCP["MCP + Plugins (mcp_client.py, plugins.py)"]
    REMOTE["Remote Nodes HTTP/SSH (harness/remote.py)"]
  end

  subgraph INFRA["Infrastructure"]
    SQLITE["RuntimeDB SQLite WAL + FTS5 (harness/db.py)"]
    CP["LangGraph Checkpoints (checkpoints.sqlite)"]
    TELEM["Telemetry & Traces (harness/telemetry.py)"]
  end

  CLI --> GRAPH
  CLI --> DAEMON
  WEB --> QUEUE
  WEB --> SCHED
  WEB --> MEM
  VOICE --> GRAPH
  DAEMON --> QUEUE
  DAEMON --> SCHED
  DAEMON --> EVENTS
  DAEMON --> RES
  DAEMON --> GRAPH
  GRAPH --> ORCH
  GRAPH --> CTX
  GRAPH --> LLM
  GRAPH --> AGENTS
  GRAPH --> REG
  GRAPH --> MEM
  REG --> META
  REG --> TERM
  REG --> DESK
  REG --> BROW
  REG --> MCP
  REG --> REMOTE
  DAEMON --> SQLITE
  MEM --> SQLITE
  TELEM --> SQLITE
```

## Monolithic Runtime Design for Raspberry Pi 4

On Raspberry Pi hardware, JARVIS intentionally runs as a modular Python monolith backed by SQLite WAL (`jarvis.sqlite` + `checkpoints.sqlite`) rather than spawning Redis, Kafka, or separate vector DB containers. Separate processes are used only where isolation or OS boundaries require them:
- Child shell/PTY jobs via `asyncio.create_subprocess_shell` and `pty.openpty()`.
- Lazy Playwright Chromium processes closed automatically after `browser_idle_close_seconds`.
- Windows UIA PowerShell worker (`desktop_uia.ps1`) on Windows hosts.
- Optional graphical-session web bridge (`jarvis-desktop.service`) separated from the headless `jarvis-daemon.service`.
