# JARVIS Persistent Personal Assistant Runtime

An autonomous, resource-aware personal assistant runtime built on top of `llm-harness` (LangGraph + LangChain tools + SQLite persistence), upgraded for continuous 24/7 operation on Ubuntu (targeting Raspberry Pi 4 ARM64) while preserving Windows desktop and standalone CLI compatibility.

## Key Capabilities

- **Core Orchestration (`harness/graph.py`, `harness/agents.py`, `harness/orchestrator.py`)**: Adaptive request routing, 12 specialized sub-agent roles, prefix-cache-friendly `plan_window()` + `build_ledger()` + `compact_dropped_history()` working notes, loop/failure guards, and evidence-based completion verification.
- **Reliable Cloud LLM Layer (`harness/llm.py`)**: Connection pooling, exponential jittered retry backoff, transient error classification, malformed tool-call JSON repair, structured-output repair, capability flags, fallback provider failover, health checks, and token/latency telemetry.
- **Universal Tools, Skills & MCP (`harness/tools/registry.py`, `harness/tools/meta_tool.py`, `harness/skills.py`, `harness/mcp_client.py`)**: Structured `ToolMetadata` + `ToolResultEnvelope`, on-demand `discover_tools`/`activate_tools`, test-before-register `create_tool` with versioning and rollback (`manage_tool`), metric-tracked `SkillLibrary`, and MCP reconnect/health tracking.
- **Async Linux Terminal & System Discovery (`harness/tools/terminal.py`, `harness/tools/sysinfo.py`)**: Async subprocess execution with process-tree termination (`os.killpg`), persistent interactive PTY sessions (`terminal_session`), SQLite-tracked background jobs (`terminal_jobs`), and host/hardware/service inspection (`system_inspect`).
- **Desktop & Browser Computer Use (`harness/tools/desktop.py`, `harness/tools/desktop_linux.py`, `harness/tools/desktop_win32.py`, `harness/tools/browser.py`)**: Accessibility-first AT-SPI (Linux) and UIA (Windows) automation with element filtering, vision/OCR fallback (`desktop_screenshot`), and lazy Playwright Chromium automation (`browser_*`) with idle auto-close.
- **6-Category Persistent Memory (`harness/memory.py`)**: Installation-level SQLite + FTS5 + zero-model hashed n-gram hybrid retrieval across `working`, `episodic`, `semantic`, `procedural`, `prospective`, and `environmental` memories, with contradiction supersession and forgetting.
- **24/7 Autonomous Runtime (`harness/daemon.py`, `harness/scheduler.py`, `harness/events.py`, `harness/resources.py`)**: Persistent daemon, 11-state durable task queue with dependencies and lease crash recovery, timezone-aware cron/interval/once/condition scheduler, debounced event bus & file watchers, prioritized notifications, and Raspberry Pi resource throttling (`pi2`/`pi4`/`pi8`).
- **Unified Interfaces (`harness/cli.py`, `harness/web.py`, `harness/voice.py`, `harness/remote.py`)**: CLI, Starlette local web dashboard & HTTP/SSE API, modular voice pipeline (wake word, energy VAD, STT/TTS with interruption), and explicit remote execution nodes (`http`/`ssh`).

## Quick Start

```bash
./setup.sh
./.venv/bin/harness doctor
./.venv/bin/harness chat
```

## Primary CLI Commands

```bash
harness chat [--thread-id ID]
harness run "task" [--thread-id ID]
harness resume --thread-id ID
harness daemon start [--foreground] [--web] [--tick 1.0]
harness daemon status | stop
harness doctor
harness tasks list | inspect <id> | cancel <id> | pause <id> | resume <id> | add "<title>"
harness schedule list | add --name N --kind interval --spec 60 --prompt "..." | cancel <id>
harness memory search "<query>" | inspect | export [--out file] | forget --id <id>
harness tools [list]
harness skills [list]
harness plugins | mcp | config
harness web [--host 127.0.0.1] [--port 8765]
harness voice [--devices] [--wav file.wav] [--push-to-talk]
harness remote list | add ... | check <id>
harness benchmark [--suite all] [--out reports/benchmark_results.json]
```

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Raspberry Pi ARM64 Setup](docs/RASPBERRY_PI_SETUP.md)
- [Linux Desktop & Browser](docs/LINUX_DESKTOP.md)
- [Daemon Runtime & Durable Tasks](docs/DAEMON_RUNTIME.md)
- [Persistent Memory System](docs/MEMORY_SYSTEM.md)
- [Autonomous Tasks, Scheduler & Events](docs/AUTONOMOUS_TASKS.md)
- [Tool, Plugin & Skill Development](docs/TOOL_DEVELOPMENT.md)
- [Voice Setup](docs/VOICE_SETUP.md)
- [Configuration Reference](docs/CONFIGURATION.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Benchmarks & Performance](docs/BENCHMARKS.md)
- [Known Limitations](docs/KNOWN_LIMITATIONS.md)
- [Implementation & Audit Report](docs/IMPLEMENTATION_REPORT.md)
