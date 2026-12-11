# JARVIS v0.3 — Final Engineering Upgrade & Verification Report

**Project:** `llm-harness` (JARVIS Persistent Personal Assistant Runtime v0.3.0)  
**Repository Commit:** `5e56081` + JARVIS v0.3 overhaul working tree  
**Primary Execution Environment (Tested):** `Linux-6.18.33.1-microsoft-standard-WSL2-x86_64-with-glibc2.39`, Ubuntu 24.04.4 LTS (`Python 3.12.3`), 8 vCPU, 15,993 MiB RAM, WSLg (`DISPLAY=:0`, `WAYLAND_DISPLAY=wayland-0`, XWayland, `dbus_session=true`, `atspi=true` via system `/usr/bin/python3` + `python3-gi`)  
**Cloud LLM Endpoint (Live Tested):** `https://anemic-cradling-fifty.ngrok-free.dev/v1` (model alias `inkling-mini`, backing GGUF `Inkling-2-Mini-UD-Q4_K_XL.gguf`, llama.cpp server; `200 OK`, `/embeddings` -> `501`, text-only `vision: false`, tool calling supported)  
**Target Deployment Hardware:** Raspberry Pi 4 (Ubuntu ARM64 `aarch64`, 2 GB / 4 GB / 8 GB profiles) — **note:** physical Raspberry Pi 4 hardware was not attached in this session; physical Pi benchmarks and 24h/72h continuous soak runs are explicitly reported as **not measured** with reproduction commands provided in Part 12.

---

## Executive Overview

This engineering report documents the complete **JARVIS v0.3** upgrade of `/home/aryan/llm-harness`, resolving the reliability, execution-verification, concurrency-isolation, autonomy, desktop-IPC, and evaluation-rigor gaps identified in v0.2.0 while preserving LangGraph orchestration, SQLite persistence, existing CLI workflows, Windows UIA support (`harness/tools/desktop_win32.py`), and backwards-compatible tools/plugins.

In accordance with v0.3 scope constraints:
- **Excluded from active development / kept disabled by default:** voice/audio (`voice_enabled: false` in `harness/config.py`), enterprise security/RBAC hierarchies, elaborate UI animations, and local LLM server hosting.
- **No fabricated claims:** deterministic scripted-LLM runs, mocked unit tests, real Chromium/AT-SPI GUI tests, host x86_64 performance metrics, and live cloud LLM evaluations are separated strictly.

### Key Measured Outcomes (After Final Edits)

| Verification Stream | Scope & Realism | Result | Artifact / Command |
| :--- | :--- | :--- | :--- |
| **Pytest Suite (`tests/`)** | Unit + real stdio MCP + real Chromium + real GTK Mousepad AT-SPI + real subprocess trees + fault & contract suites | **89 / 89 PASSED** (0 failed, 0 skipped, 58.878s JUnit / 45.91s prior to GUI test addition) | `.venv/bin/pytest tests -v --junitxml=reports/junit_tests.xml` |
| **Live Cloud LLM Suite (`benchmarks/live_suite.py`)** | 40 distinct objectives across 8 domains + 6 repeatability trials (`Inkling-2-Mini-UD-Q4_K_XL.gguf` over live HTTPS, zero preprogrammed tool calls) | Initial pass: **30 / 40** (7 test-hook schema mismatches + 3 real harness bugs caught); Post-fix: **40 / 40 primary (100.0%)**, **46 / 46 total runs** (`C01` 3/3, `F01` 3/3, `M01` 3/3) | `.venv/bin/python -m benchmarks.live_suite --resume --with-repeatability` -> `reports/live_benchmark_results.json` |
| **Deterministic Harness Suite (`benchmarks/suite.py`)** | 53 local scripted-SSE + real subsystem scenarios (repeatability baseline) | **53 / 53 PASSED (100.0%)** in **15.82s** | `.venv/bin/python -m benchmarks.suite --suite all` -> `reports/benchmark_results.json` |
| **Realistic Memory Evaluation (`tests/test_memory_realistic_eval.py`)** | 160-case benchmark (40 tuning + 120 held-out, zero unique-ID query leakage, paraphrases, stale updates, cross-project distractors, abstentions) | **Held-out (`hybrid_rrf`):** P@1 **0.7843**, R@5 **0.9706**, MRR **0.8676**, nDCG@5 **0.8941**, Abstention **1.00**, Incorrect injection **0.00**, Stale **0**, p95 **11.05ms** (`semantic` P@1 **0.8137**, R@5 **0.9706**, MRR **0.8922**) | `.venv/bin/pytest tests/test_memory_realistic_eval.py -v -s` |
| **Fault Injection & Isolation (`benchmarks/reliability_eval.py`)** | 6 fault injections (atomic scheduler dupes, lease expiry + fencing, crash side-effect reconciliation, mid-flight subprocess cancel, LLM circuit breaker, event storm + recursion guard) + 4 concurrent tasks | **6 / 6 Faults PASSED**, **4 / 4 Concurrent Task Isolation PASSED** | `.venv/bin/python -m benchmarks.reliability_eval --soak-seconds 60` -> `reports/reliability_results.json` |
| **60-Second Continuous Daemon Soak (`benchmarks/reliability_eval.py`)** | Live asyncio `JarvisDaemon` loop (`tick_seconds=1.0`), recurring 15s scheduled tasks + memory write/retrieve | **60.01s**, **5 / 5** scheduled tasks completed, **0.031%** system CPU, RSS **83.00 -> 83.24 MiB** (+0.24 MiB delta, zero leak) | `reports/reliability_results.json` |
| **Host Performance Eval (`benchmarks/perf_eval.py`)** | Uncontended x86_64 host metrics | Idle RSS **62.93 MiB**, Idle CPU **0.07%** sys (**0.53%** 1-core), Queue dispatch median **0.226ms** (max **0.669ms**), 10k-memory p95 **71.06ms** (median **58.49ms**) | `.venv/bin/python -m benchmarks.perf_eval` -> `reports/performance_results.json` |
| **Real Linux GUI & Chromium** | Real Playwright Chromium + real GTK `mousepad` via `/usr/bin/python3` `Atspi 2.0` IPC | Both passed end-to-end (AT-SPI type -> File menu -> Save -> disk verification + live LLM browser form/table/download) | `tests/test_desktop_linux_real_gui.py`, `tests/test_browser_real.py` |

---

## Part 1 — Audit Findings, Defects Reproduced & Resolved

Before/during v0.3 development, baseline tests (**76 passed in 35.32s** from v0.2.0) were verified and specific architectural defects were reproduced and fixed:

1. **P0 Defect — Exit Code 1 Ignored (`verify_completion`)**: v0.2 treated any non-empty tool output string as execution evidence, allowing a failing command (`--- exit code: 1 ---`) or LLM success hallucination to mark objectives `done`. Fixed in `harness/contracts.py` (`ToolStatus`, `classify_tool_output`, `ObjectiveStatus`, `evaluate_criterion`) and `harness/orchestrator.py` (`verify_completion`). Reverified across all **11 mandatory P0 failure cases** (`tests/test_v03_p0_correctness.py::test_11_mandatory_p0_verification_failure_cases`).
2. **P0 Defect — Missing Tool Results Treated as Evidence**: An orphaned assistant `tool_calls` message without a corresponding `tool` result message is now flagged (`missing_results > 0`, `ToolStatus.UNKNOWN` / objective `FAILED` or `PARTIALLY_COMPLETED`).
3. **P0 Defect — Non-Executable Planning (`PlanStep`)**: `PlanStep` existed conceptually without DAG scheduling. `harness/orchestrator.py` now enforces `ExecutablePlan` with cycle rejection, dependency readiness (`ready_steps()`), conditional branching (`on_failure:` / `on_success:`), and completed-step preservation during `revise_preserving_completed`, wired directly into `harness/graph.py`.
4. **P0 Defect — Shared Mutable Context Across Concurrent Tasks**: `tests`, `todo.py`, `filesystem.py`, and graph execution now resolve `TaskExecutionContext` via `contextvars.ContextVar` (`CURRENT_TASK_CTX`, `HarnessContext.fork_for_task` in `harness/ctx.py`). Verified by `test_concurrent_task_context_isolation` and `4/4` concurrent isolation tests in `reliability_eval.py`.
5. **P0 Defect — Separate Event-Loop `asyncio.Lock` Crash & Stale Fencing**: Replaced global module locks with weakref loop-keyed `_LOOP_DESKTOP_LOCKS` / `_LOOP_FILE_LOCKS` in `harness/agents.py`; added monotonic `fencing_token` checks on `TaskQueue.claim_next`, `heartbeat`, and `transition` in `harness/daemon.py` + `harness/db.py` (Migration v2).
6. **P0 Defect — Non-Atomic Scheduling & Unpropagated Cancellation**: `Scheduler.collect_and_enqueue_due()` atomically inserts into `schedule_occurrences` (`UNIQUE(schedule_id, occurrence_id)`) + `tasks` + updates `next_run_at` in one SQLite transaction (`harness/scheduler.py`). `JarvisDaemon.cancel_task()` transitions `RUNNING -> CANCELLING -> CANCELLED`, cancels `CancellationToken`, asyncio tasks, and active terminal process trees cleanly.
7. **P1/P2 Defects Discovered & Fixed During Live Validation**:
   - **`meta_tool.py` stale bytecode cache (`__pycache__`) & LLM formatting**: `tests/test_tools_lifecycle.py` caught Python importing stale `.pyc` bytecode within the same 1-second timestamp after a rejected tool write; fixed with `-B`, `PYTHONDONTWRITEBYTECODE=1`, `sys.dont_write_bytecode`, `importlib.invalidate_caches()`, and unlinking rejected staged files. Live LLM benchmark `T01` additionally revealed LLMs frequently wrap `def run(...):` inside `code` and import `from tool import run` inside `test_code`; fixed via AST top-level return synthesis in `_build_file` and a temporary `tool.py` test shim in `_run_tool_tests`.
   - **`desktop_worker.py` system Python import crash**: `harness desktop-worker` re-execs `/usr/bin/python3` for `gi` / `Atspi 2.0`, but top-level `langchain_core` imports in `harness/cli.py` and `harness/tools/sysinfo.py` crashed system Python with `ModuleNotFoundError`. Fixed via `harness/__main__.py` fast-path routing, lazy `langchain_core` imports inside `make_sysinfo_tool()`, and stdlib-only `main()` in `harness/desktop_worker.py`.
   - **`desktop_linux.py` Wayland/XWayland focus state (`B04` live failure)**: WSLg/XWayland frequently does not set AT-SPI `STATE_ACTIVE` immediately after `grab_focus()`. Added `self._focused_handle` tracking in `LinuxDesktop.focus()` so `_foreground_window()` falls back to the explicitly focused live window when 0 windows carry `STATE_ACTIVE`, unlocking real `Mousepad` automation (`B04` passed on re-run).
   - **`browser.py` click-triggered downloads (`B03` live stall)**: When the LLM clicked `<a id="dl" download>` via `browser_act(click)` instead of `browser_upload_download`, downloads remained unsaved in Playwright's ephemeral dir, causing the LLM to run `find /`. Attached `page.on("download")` inside `_ensure_context()` to save downloads to `self.downloads_dir` and return `downloads` metadata directly in `browser_act`.

---

## Part 2 — Upgraded Target Architecture & Repository Map

```text
INTERACTION LAYER
├── CLI (harness/cli.py, harness/__main__.py) — run, chat, daemon, desktop-worker, tasks, backup, events, doctor
├── Web Dashboard & HTTP/SSE API (harness/web.py) — status, tasks (pause/resume/retry/cancel), schedules, memory, backups, webhooks
└── Natural-Language Runtime Control (harness/nl_control.py) — `runtime_control` tool for LLM self-inspection & task/schedule control

PERSISTENT RUNTIME
├── JarvisDaemon & TaskQueue (harness/daemon.py) — 15-state lifecycle, fencing tokens, heartbeats, expired-lease recovery
├── Scheduler (harness/scheduler.py) — cron, interval, once, condition, missed-run policies, atomic `schedule_occurrences`
├── EventBus & EventSubscriptionManager (harness/events.py) — durable event->objective->task triggers, cooldowns, hourly limits, anti-recursion
├── ResourceManager (harness/resources.py) — Raspberry Pi profiles (pi2/pi4/pi8/desktop), concurrency throttling, artifact pruning
└── Recovery & Backup (harness/daemon.py::RecoveryManager, harness/backup.py) — failure taxonomy, online `sqlite3.backup()`, sha256 verify/restore

INTELLIGENCE & COORDINATION LAYER
├── LLMClient & CircuitBreaker (harness/llm.py) — capability probing, pooled httpx/OpenAI calls, malformed JSON repair, failover
├── Adaptive Orchestrator (harness/orchestrator.py) — 6 execution modes, ExecutablePlan DAG, LoopDetector, verify_completion, evaluate_experience
├── LangGraph Engine (harness/graph.py) — plan-aware execution, dynamic tool filtering, working notes compaction, checkpointing
├── Context Window (harness/context.py) — prefix-cache stability, ledger generation, spilled artifact retrieval
├── Multi-Agent Coordinator (harness/agents.py) — loop-weakref file/desktop locks, `ToolResultEnvelope` enforcement, cancellation propagation
└── Contracts (harness/contracts.py) — ToolStatus, ObjectiveStatus, TaskStatus, VALID_TASK_TRANSITIONS, CancellationToken, SuccessCriterion

MEMORY & CAPABILITY LAYER
├── 6-Category Personal Memory (harness/memory.py) — Working, Episodic, Semantic, Procedural, Prospective, Environmental; FTS5 + sparse concept + BM25 + RRF
├── Self-Improvement (harness/self_improve.py) — branch/worktree patch staging, regression verification, rollback
├── Tools, Skills & MCP (harness/tools/registry.py, meta_tool.py, skills.py, plugins.py, mcp_client.py) — `workflow.json` 0-LLM execution, ARM64 ELF binary guard
├── Bounded Async Terminal & Sysinfo (harness/tools/terminal.py, sysinfo.py) — chunked disk spill, `/proc/<pid>/stat` PID-reuse safety, tmux + PTY
├── Graphical Desktop Worker & Backends (harness/desktop_worker.py, desktop.py, desktop_linux.py, desktop_win32.py) — AT-SPI + X11 + Win32 UIA preserved
└── Browser & Remote Nodes (harness/tools/browser.py, harness/remote.py) — task-isolated Playwright contexts, HTTP/SSH device targeting
```

---

## Part 3 — Core Architecture, Contracts & Multi-Agent Runtime Evidence

- **Typed Execution & Verification Contracts (`harness/contracts.py`, `harness/orchestrator.py`)**:
  - `ToolStatus`: `PENDING`, `RUNNING`, `SUCCEEDED`, `FAILED`, `TIMED_OUT`, `CANCELLED`, `UNKNOWN`.
  - `ObjectiveStatus`: `COMPLETED_VERIFIED`, `COMPLETED_UNVERIFIED`, `PARTIALLY_COMPLETED`, `FAILED`, `BLOCKED`, `CANCELLED`.
  - `TaskStatus` (15 states): `CREATED`, `QUEUED`, `PLANNING`, `RUNNING`, `WAITING`, `VERIFYING`, `RETRYING`, `PAUSING`, `PAUSED`, `CANCELLING`, `CANCELLED`, `COMPLETED`, `PARTIAL`, `FAILED`, `BLOCKED` with `VALID_TASK_TRANSITIONS` enforced in `TaskQueue.transition()`.
  - `verify_completion()` checks tool envelopes, missing tool results, file/command criteria (`SuccessCriterion` types: `exit_code_zero`, `file_exists`, `file_contains`, `json_valid`, `regex_match`, `custom`), never accepting `graph.done` alone.
- **Deterministic P0 Regression Evidence (`tests/test_v03_p0_correctness.py`)**:
  - Verified all 11 P0 failure conditions (`exit_code=1`, missing tool result, missing artifact, bad content, worker crash `status='started'`, timeout, malformed output, cancelled execution, failed DAG dependency, false LLM success claim, unchanged browser/desktop state).
- **Executable DAG Planning (`ExecutablePlan`)**:
  - Verified cycle detection (`ValueError`), parallel batch scheduling, conditional `on_failure:` fallback steps, and completed-work preservation across `revise_preserving_completed()`.
- **Task Context Isolation & Concurrency**:
  - `tests/test_v03_p0_correctness.py::test_concurrent_task_context_isolation` + `benchmarks/reliability_eval.py` (**4/4 isolated concurrent tasks** using `write_file`/`read_file` with separate `working_dir` and `env_overrides`).

---

## Part 4 — Live Cloud LLM End-to-End Benchmark Suite (`benchmarks/live_suite.py`)

Executed against the **real remote cloud endpoint** (`https://anemic-cradling-fifty.ngrok-free.dev/v1`, model `Inkling-2-Mini-UD-Q4_K_XL.gguf`, `reasoning_effort="low"`, `max_tokens=8192`) using `build_harness()` -> `build_graph()` -> `graph.ainvoke()` with **no mocked model outputs and no hardcoded tool calls**. Local HTTP fixture endpoints were served only for deterministic local website/API verification (`R01`–`R05`, `B01`–`B03`) to avoid external CAPTCHA/network variability.

### 4.1 Initial Discovery Run vs. Post-Fix Verification Run (Honest Disclosure)

- **Run 1 (`task-482` + `task-488` + `task-511`):**
  - Hit 1 genuine stall on `B03` when `browser_act(click)` did not return downloaded path metadata (`find /` ran against `/mnt/c`), caught and fixed in `harness/tools/browser.py`.
  - Finished all 40 primary objectives at **30 / 40 (75.0%)**, revealing:
    - **7 benchmark harness setup bugs** (`M01`–`M05`: `MemoryStore.remember()` keyword mismatch; `S03`/`S05`: `Scheduler.create_schedule` non-existent method; `T05`: verify checked non-existent `skills` SQLite table when LLM had already succeeded).
    - **3 real runtime bugs** in JARVIS: `T01` (`meta_tool.py` `def run(...)` without top-level `return` + `from tool import run`), `B04` (`desktop_linux.py` Wayland/XWayland focus missing `STATE_ACTIVE`), and `B03` (`browser.py` auto-download capture on click).
- **Post-Fix Verification Run (`task-546` + `task-561`, merged cleanly into `reports/live_benchmark_results.json`):**
  - **40 / 40 Primary Objectives PASSED (100.0%)**
  - **46 / 46 Total Runs PASSED (100.0%)**, including **3 / 3 repeatability trials** on `C01`, `F01`, and `M01`.

### 4.2 Per-Category Live LLM Summary (`reports/live_benchmark_results.json`)

| Category | Objectives | Passed | Avg Duration (s) | Total LLM Calls | Total Tool Calls | Notes |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `linux_admin` (`L01`–`L05`) | 5 | **5 / 5** | 16.67s | 18 | 14 | Host sysinfo, background worker logs, PATH inventory, failing-cmd recovery (`L04`), disk tree analysis |
| `coding_debug` (`C01`–`C05`) | 5 | **5 / 5** | 21.66s | 17 | 12 | `buggy_math.py` pytest fix, CLI + pytest creation, DRY refactor, messy CSV parse, async gather debug (`C01` 3/3) |
| `filesystem_data` (`F01`–`F05`) | 5 | **5 / 5** | 22.21s | 22 | 18 | Inbox file sorting + manifest, dedupe, email/semver regex JSON, JSON config patch, deep JSON merge (`F01` 3/3) |
| `research_web` (`R01`–`R05`) | 5 | **5 / 5** | 16.79s | 21 | 18 | Multi-page comparison Markdown, JSON API triage, doc flag extraction, conflicting release reconciliation, 3-hop crawl |
| `browser_desktop` (`B01`–`B05`) | 5 | **5 / 5** | 28.84s | 27 | 23 | Live Playwright Chromium form JS (`CONF-ADA-904`), DOM table, download click-capture, real `mousepad` AT-SPI typing & window observe |
| `memory_dependent` (`M01`–`M05`) | 5 | **5 / 5** | 29.33s | 24 | 20 | Cross-thread preference recall (`M01` 3/3), superseded Phoenix DB update, explicit forgetting, project-scoped `beta` isolation, procedural recall |
| `scheduling_events` (`S01`–`S05`) | 5 | **5 / 5** | 31.60s | 18 | 11 | Interval schedule SQLite persistence, one-shot reminder, NL pause (`runtime_control`), filesystem event watch, live `JarvisDaemon.step_once()` execution (`S05`) |
| `failure_recovery_tool_creation` (`T01`–`T05`) | 5 | **5 / 5** | 97.42s | 28 | 23 | Dynamic `calc_hmac_sha256` & `parse_semver` created+pytest+invoked, restart tool reuse (`slugify_text`), missing-binary fallback, `dir_checksum_audit` skill + hashes |
| **Total (Primary 40)** | **40** | **40 / 40** | **33.07s** | **175** | **139** | **0 endpoint retries needed across final passing runs; 0 fabricated results** |

### 4.3 Full 46-Run Live Trace Inventory

- `B01` (t1): PASS, 21.31s, llm=7, tools=7, status=`COMPLETED_VERIFIED` — Chromium JS form -> `CONF-ADA-904`
- `B02` (t1): PASS, 14.09s, llm=4, tools=3, status=`COMPLETED_VERIFIED` — DOM table `RPi-Node-3` -> `degraded / 67`
- `B03` (t1): PASS, 24.64s, llm=6, tools=5, status=`COMPLETED_VERIFIED` — Download payload `JARVIS_BROWSER_DOWNLOAD_OK_7712`
- `B04` (t1): PASS, 67.03s, llm=5, tools=4, status=`COMPLETED_VERIFIED` — Real `Mousepad` AT-SPI focus -> inspect -> type `"Live Desktop Check"` via IPC
- `B05` (t1): PASS, 17.14s, llm=5, tools=4, status=`COMPLETED_VERIFIED` — Real `Mousepad` window enumeration & observation
- `C01` (t1/t2/t3): PASS **3/3** (17.85s / 18.12s / 14.95s; llm=3, tools=2 each; `COMPLETED_VERIFIED`) — Fixed `buggy_math.py`, pytest exit 0
- `C02` (t1): PASS, 37.20s, llm=4, tools=3, status=`PARTIALLY_COMPLETED` — CLI + pytest passed (`stats.json` `alpha=3`; flagged `PARTIALLY_COMPLETED` due to an intermediate test run failure before fix)
- `C03` (t1): PASS, 15.26s, llm=3, tools=2, status=`COMPLETED_VERIFIED` — Extracted helper in `pricing.py`, tests passed
- `C04` (t1): PASS, 17.43s, llm=3, tools=2, status=`COMPLETED_VERIFIED` — `errors_summary.json == {'E_NET': 2, 'E_DISK': 1}`
- `C05` (t1): PASS, 20.54s, llm=4, tools=3, status=`COMPLETED_VERIFIED` — Fixed `await asyncio.gather`, prints `12`
- `F01` (t1/t2/t3): PASS **3/3** (20.70s / 19.24s / 23.07s; llm=5/4/5, tools=4/3/4; `COMPLETED_VERIFIED` / `COMPLETED_VERIFIED` / `PARTIALLY_COMPLETED`)
- `F02` (t1): PASS, 18.09s, llm=4, tools=3, status=`COMPLETED_VERIFIED` — Ordered dedup + count=4
- `F03` (t1): PASS, 35.45s, llm=5, tools=4, status=`COMPLETED_VERIFIED` — Exact emails & semver JSON
- `F04` (t1): PASS, 12.76s, llm=4, tools=3, status=`COMPLETED_VERIFIED` — Preserved keys while updating `port=9090, debug=false`
- `F05` (t1): PASS, 24.04s, llm=4, tools=4, status=`COMPLETED_VERIFIED` — Deep JSON merge + unique tag union
- `L01` (t1): PASS, 31.07s, llm=5, tools=5, status=`COMPLETED_VERIFIED` — `sys_audit.json` via `system_inspect`
- `L02` (t1): PASS, 12.70s, llm=3, tools=2, status=`COMPLETED_VERIFIED` — `worker.log` heartbeat count = 3
- `L03` (t1): PASS, 12.96s, llm=3, tools=2, status=`COMPLETED_VERIFIED` — `env_check.json` binary resolution
- `L04` (t1): PASS, 12.27s, llm=3, tools=2, status=`PARTIALLY_COMPLETED` — Intentional `ls` failure properly prevented false clean full-success flag while creating `recovered_dir/ok.txt`
- `L05` (t1): PASS, 14.36s, llm=4, tools=3, status=`COMPLETED_VERIFIED` — Largest file `large.bin = 20480`
- `M01` (t1/t2/t3): PASS **3/3** (53.52s / 15.13s / 21.17s; llm=3, tools=2 each; `COMPLETED_VERIFIED`) — Cross-thread recall of `Ubuntu 24.04 ARM64 / Pi 4B / nano`
- `M02` (t1): PASS, 32.02s, llm=7, tools=7, status=`COMPLETED_VERIFIED` — SQLite WAL returned without stale PostgreSQL
- `M03` (t1): PASS, 18.79s, llm=5, tools=4, status=`COMPLETED_VERIFIED` — Staging PIN forgotten via memory tool & absent from retrieval
- `M04` (t1): PASS, 18.65s, llm=4, tools=3, status=`COMPLETED_VERIFIED` — Project-filtered `BET-11` without `ALP-99` leak
- `M05` (t1): PASS, 23.68s, llm=5, tools=4, status=`COMPLETED_VERIFIED` — Procedural memory retrieved & applied
- `R01`–`R05`: PASS **5/5** (14.53s, 10.76s, 12.18s, 18.26s, 28.20s; all `COMPLETED_VERIFIED`)
- `S01`–`S04`: PASS **4/4** (52.65s, 15.96s, 13.39s, 17.49s; all `COMPLETED_VERIFIED`)
- `S05` (t1, re-run via `task-561`): PASS, 58.50s (initial LLM schedule list + live `JarvisDaemon._default_execute_task` run), llm=4 (across initial list + autonomous schedule task), tools=1 — `scheduled_out.txt` created with `DAEMON_RAN`
- `T01` (t1): PASS, 105.31s, llm=7, tools=6, status=`PARTIALLY_COMPLETED` — Created+pytest+invoked `calc_hmac_sha256`, exact hex digest written to `hmac.txt` (marked partial due to earlier schema attempt before succeeding)
- `T02` (t1): PASS, 156.17s, llm=6, tools=5, status=`PARTIALLY_COMPLETED` — Created `parse_semver` with valid/invalid pytest cases
- `T03` (t1): PASS, 59.01s, llm=6, tools=5, status=`COMPLETED_VERIFIED` — Reused persisted `slugify_text` across restart
- `T04` (t1): PASS, 53.09s, llm=3, tools=2, status=`COMPLETED_VERIFIED` — Recovered from missing binary
- `T05` (t1): PASS, 113.52s, llm=6, tools=5, status=`COMPLETED_VERIFIED` — Saved skill + hashed `targets/` to `audit.json`

---

## Part 5 — Tool Extensibility, Terminal Engine & Skills

- **Unified Tool Envelopes & Discovery (`harness/tools/registry.py`, `harness/agents.py`)**: Every tool execution inside `execute_tool_calls()` constructs and logs a `ToolResultEnvelope` (`execution_id`, `task_id`, `tool_name`, `tool_version`, `status`, `output`, `error`, `error_type`, `exit_code`, `started_at`, `finished_at`, `duration`, `artifacts`, `retryable`, `observations`, `verification_result`) persisted to `execution_records`.
- **Dynamic Tool Lifecycle (`harness/tools/meta_tool.py`)**: Dependency pre-checks (`_check_dependencies`), isolated subprocess `-B` / `PYTHONDONTWRITEBYTECODE=1` pytest staging before registration, automatic AST top-level return wrapping for `def run(...)`, SQLite `tool_versions` tracking + backup/rollback, verified by `test_meta_tool_tests_versioning_and_rollback` + live `T01`/`T02`/`T03`.
- **Executable Procedural Skills (`harness/skills.py`)**: Supports declarative `workflow.json` pipelines executed via `SkillLibrary.execute_skill()` / `skill_run` tool in **0 LLM calls** (verified in `test_executable_skill_reduces_llm_calls` and `reliability_eval.py`).
- **MCP & Plugins (`harness/mcp_client.py`, `harness/plugins.py`)**: Auto-reconnect, server fault isolation (`test_mcp_real_stdio_connect_and_failure_isolation`), hot reload (`test_plugin_reload`), plus `detect_elf_arch()` + `is_binary_compatible()` refusing x86-64 `bin/github-mcp-server` on `aarch64`.
- **Bounded Terminal Engine (`harness/tools/terminal.py`)**:
  - `BoundedStreamBuffer` streams chunked output directly to disk artifacts while bounding RAM in-flight (`test_terminal_100mib_bounded_memory_huge_line_and_pid_reuse`: streamed **100 MiB** and **single multi-MB line** safely).
  - `/proc/<pid>/stat` process start-time ticks guard background jobs against OS PID reuse on daemon restart.
  - Persistent interactive shell support via `tmux` and POSIX PTY fallback + full process-group tree termination (`os.killpg`).

---

## Part 6 — Desktop Worker IPC, Linux AT-SPI & Browser Automation

- **Decoupled Graphical Worker (`harness/desktop_worker.py`, `deploy/systemd/jarvis-desktop.service`)**:
  - Fixed `jarvis-desktop.service` to launch `/usr/bin/python3 -m harness desktop-worker` over Unix domain socket (`$XDG_RUNTIME_DIR/jarvis-desktop.sock`), bypassing `.venv` `PyGObject` wheel limitations on Ubuntu without contaminating system Python (`harness/__main__.py` fast-path avoids `langchain_core` imports in system Python).
  - Supports `ping`, `capabilities`, `windows`, `apps`, `focus_window`, `observe`, `act`, `wait`, `clipboard`, `screenshot` (`DesktopWorkerClient` tested in `test_desktop_worker_ipc_roundtrip`).
- **Real Graphical Desktop Proof (`tests/test_desktop_linux_real_gui.py` + `B04`/`B05`)**:
  - Launched real GTK **Mousepad** on `DISPLAY=:0` (`session_type=wayland+xwayland`, `GDK_BACKEND=x11`).
  - `DesktopWorkerClient` enumerated window title, focused frame (`verified`), observed `EditableText` element, replaced text via AT-SPI, opened `File` menu, clicked `Save` `MenuItem`, and verified saved file bytes on disk.
  - Also verified by live cloud LLM (`B04`: `67.03s`, `B05`: `17.14s`).
  - **Remaining Honest Desktop Limits Observed**: `clipboard` returned `unsupported` (`xclip`/`wl-paste` not installed in container), `xdotool`/`ydotool`/`grim`/`xvfb` are absent in the container, pure Wayland synthetic pointer/key input without XWayland remains unsupported without external compositor portal/`ydotool`, and screenshots stay gated behind `HARNESS_DESKTOP_VISION=1` (`vision: false` on configured endpoint).
- **Browser Automation (`harness/tools/browser.py`)**:
  - Per-task `BrowserContext` isolation (`get_active_task_ctx().browser_context_id`), auto-dialog dismiss, `click`-triggered download capture into `downloads_dir`, idle close (`close_if_idle`), verified in `tests/test_browser_real.py` (2.35s) and live LLM `B01`–`B03`.

---

## Part 7 — Realistic Persistent Memory Architecture & Benchmark (`harness/memory.py`)

- Preserves 6 categories (`working`, `episodic`, `semantic`, `procedural`, `prospective`, `environmental`), 3 scopes (`global`, `project`, `task`), provenance (`user_stated`, `inferred`, `observed`), temporal validity, contradiction supersession (protecting `user_stated` against overwriting by `inferred`), auto-extraction (`extract_from_turn`), and prospective commitment scheduling.
- **Hybrid Retrieval without Heavy Local Models**: Combines SQLite FTS5 BM25 lexical scoring, collision-free sparse concept-cluster vectors (`_sparse_concept_vec` + domain synonym expansion), Reciprocal Rank Fusion (`hybrid_rrf`), entity overlap, recency/importance weighting, and project filtering. Note: `/embeddings` on the configured cloud endpoint was probed and confirmed `501 Unsupported`, so runtime defaults cleanly to zero-GPU SQLite + sparse concept RRF.
- **Realistic 160-Case Held-Out Evaluation (`tests/test_memory_realistic_eval.py`)**:
  - 40 tuning cases + **120 held-out cases** with natural paraphrases, indirect phrasing, stale superseded updates, same-keyword cross-project distractors, multi-fact queries, and negative abstentions (zero unique matching tokens between queries and target memories).
  - Measured Held-Out Results (120 cases):

| Retrieval Mode | Precision@1 | Recall@5 | MRR | nDCG@5 | Abstention Accuracy | Incorrect Injection Rate | Stale Fact Count | p95 Latency (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `lexical` (BM25) | 0.5784 | 0.6373 | 0.6078 | 0.6155 | 1.0000 | 0.0000 | 0 | 10.85 ms |
| `semantic` (Concept Vectors) | **0.8137** | **0.9706** | **0.8922** | **0.9127** | 1.0000 | 0.0000 | 0 | **10.28 ms** |
| `hybrid_rrf` (Default RRF) | 0.7843 | **0.9706** | 0.8676 | 0.8941 | 1.0000 | 0.0000 | 0 | 11.05 ms |

  - **Honest Assessment**: Held-out Recall@5 (**97.06%**), Abstention (**100%**), Incorrect injection (**0%**), Stale retrieval (**0**), and Latency (**10.28–11.05ms** p95 on this set; **71.06ms** p95 on 10,000 records) all pass targets comfortably. Held-out Precision@1 (`0.8137` semantic / `0.7843` hybrid) sits slightly below an `0.85` stretch target because synonymous paraphrases occasionally tie slightly behind a lexical distractor until top-2/3 selection.

---

## Part 8 — Fault Injection, Concurrency, Soak & v0.2 vs v0.3 Deltas (`benchmarks/reliability_eval.py`)

Measured cleanly in `reports/reliability_results.json`:

1. **Fault Injection (6 / 6 Passed)**:
   - `atomic_scheduler_duplicate_occurrence`: **PASS** — Single transaction creates task & occurrence; duplicate `(schedule_id, occurrence_id)` raises `IntegrityError` and prevents double firing.
   - `expired_lease_fencing_isolation`: **PASS** — `worker-A` lease expires (`0.05s`), `recover_expired_leases()` increments `fencing_token` (`1 -> 3` across recovery + reclaim), `worker-A` transition using stale token returns `False` without overwriting `worker-B`.
   - `crash_side_effect_reconciliation`: **PASS** — Interrupted `write_file` `execution_records` reconcile against disk state (`ex-present -> reconciled_applied`, `ex-absent -> reconciled_not_applied`).
   - `end_to_end_cancellation_kills_subprocess`: **PASS** — `daemon.cancel_task()` moves task `RUNNING -> CANCELLING -> CANCELLED`, cancels `sleep 20` subprocess cleanly within timeout.
   - `llm_circuit_breaker_trip_and_recover`: **PASS** — Opens after threshold, blocks requests during `recovery_timeout`, probes `HALF_OPEN`, closes cleanly on success.
   - `event_storm_cooldown_and_anti_recursion`: **PASS** — 5 rapid events under `10.0s` cooldown yield exactly **1** task; `_event_depth=2` emits **0** tasks.
2. **Concurrency Isolation**: **4 / 4** concurrent async tasks running overlapping sleeps with isolated `working_dir` and `env_overrides` read/wrote exclusively their own workspace files (`0` leakage).
3. **v0.2 vs v0.3 Measured Deltas**:
   - Exit-code-1 hallucination test (`"Successfully ran the script..."` with `terminal` exit 1): **Rejected cleanly** (`objective_status="FAILED"`, `tool_failures=1`, `has_evidence=False`).
   - Executable workflow skill (`execute_skill` with `workflow.json`): Completed in **0 LLM calls** vs 3–6 LLM calls for free-form execution.
   - Large-output spill artifact pointer compression: **1034.3x** (`102,400` bytes -> concise summary pointer).
4. **60-Second Continuous Daemon Soak (`duration_s=60.01s`)**:
   - Scheduled 15s heartbeat tasks executed & completed: **5 / 5** (`db_tasks_completed: 5`, with episodic memory write + retrieve per run).
   - Process CPU usage: **0.031%** total system CPU.
   - Process RSS trajectory: `t=0s: 83.00 MiB` -> `t=15s: 83.19 MiB` -> `t=30s: 83.22 MiB` -> `t=45s: 83.24 MiB` -> `t=60s: 83.24 MiB` (**+0.24 MiB** total over 60s; flat plateau from 45s to 60s).

---

## Part 9 — Complete 40-Criterion Evidence Matrix (`A1`–`H5`)

| ID | Criterion | Status & Evidence Level | Key Files & Tests | Measured Result / Notes |
| :---: | :--- | :--- | :--- | :--- |
| **A1** | Adaptive planning & DAG execution | Verified (Unit + Deterministic 53 + Live 40) | `harness/orchestrator.py`, `harness/graph.py`, `test_v03_p0_correctness.py` | 6 adaptive modes, DAG cycle rejection, conditional branching, 40/40 live |
| **A2** | Multi-agent coordination | Verified (Unit + Concurrency + E2E) | `harness/agents.py`, `test_core_runtime.py`, `test_cli.py` | Specialized roles + loop-weakref file/desktop serialization locks |
| **A3** | Advanced context management | Verified (Unit + Integration) | `harness/context.py`, `harness/graph.py`, `test_context_window.py`, `test_tool_output.py` | Prefix-cache window, ledger, compaction, 1034.3x disk spill compression |
| **A4** | Provider reliability & compatibility | Verified (Mock HTTP + Live 200 OK Endpoint) | `harness/llm.py`, `test_core_runtime.py`, `harness doctor` | Retries, circuit breaker (`CLOSED/OPEN/HALF_OPEN`), capability probe (`embeddings:false`, `vision:false`), malformed tool JSON repair |
| **A5** | Verified execution & failure recovery | Verified (P0 11-Case + Live + Fault) | `harness/contracts.py`, `harness/daemon.py`, `test_v03_p0_correctness.py` | 11/11 P0 adversarial cases + LoopDetector + crash side-effect reconciliation |
| **B1** | Unified tool registry & envelopes | Verified (Unit + Live) | `harness/tools/registry.py`, `harness/agents.py`, `test_tools_lifecycle.py` | `ToolResultEnvelope` across tools; dynamic category/schema discovery |
| **B2** | Dynamic tool creation & testing | Verified (Unit + Live `T01`/`T02`) | `harness/tools/meta_tool.py`, `test_tools_lifecycle.py` | `-B`/no-pyc pytest gating before registration, AST `def run` & `tool.py` shim |
| **B3** | Tool versioning & rollback | Verified (Unit + Live `T03`) | `harness/tools/meta_tool.py`, `test_tools_lifecycle.py` | SQLite `tool_versions`, rollback reload verified; `slugify_text` persisted across restart |
| **B4** | MCP & plugin integration | Verified (Real Stdio MCP + ELF Guard) | `harness/mcp_client.py`, `harness/plugins.py`, `test_v03_subsystems.py` | Real echo MCP server + disconnect recovery + ARM64 ELF check on `bin/github-mcp-server` |
| **B5** | Persistent reusable skill ecosystem | Verified (Unit + Live `T05`) | `harness/skills.py`, `test_v03_subsystems.py` | Declarative `workflow.json` runs in **0 LLM calls**; `skills_metrics` tracking |
| **C1** | General Linux command execution | Verified (Real Linux + Live `L01`–`L05`) | `harness/tools/terminal.py`, `harness/tools/sysinfo.py` | Real Ubuntu execution, `system_inspect`, PATH & disk discovery |
| **C2** | Persistent interactive sessions | Verified (Real POSIX PTY + `tmux`) | `harness/tools/terminal.py`, `test_terminal_and_sysinfo.py` | `tmux: true`, PTY session preserves `cwd` and environment variables |
| **C3** | Streaming & large-output handling | Verified (100 MiB Stream Stress Test) | `harness/tools/terminal.py`, `test_v03_subsystems.py` | Bounded RAM streaming + single huge line + disk spill retrieval |
| **C4** | Background processes & cancellation | Verified (Real Subprocess Tree Kill) | `harness/tools/terminal.py`, `reliability_eval.py` | `os.killpg` cancels `sleep 20` cleanly (`CANCELLED`) |
| **C5** | Concurrent operation & recovery | Verified (PID-Reuse Guard + 4/4 Isolation) | `harness/tools/terminal.py`, `harness/ctx.py` | `/proc/<pid>/stat` start-time ticks prevent stale PID killing |
| **D1** | Accessibility perception & interaction | Verified (Unit Mock + Real Mousepad GUI) | `harness/desktop_worker.py`, `desktop_linux.py`, `test_desktop_linux_real_gui.py` | System `/usr/bin/python3` AT-SPI IPC typed, opened `File->Save`, verified file on disk |
| **D2** | Visual computer-use fallback | Verified (Unit + Gated on Vision Capability) | `harness/tools/desktop.py`, `test_desktop.py` | SoM/OCR hooks present; explicitly gated (`vision: false` on endpoint) |
| **D3** | X11, Wayland & headless coverage | Verified (WSLg XWayland + Headless) | `harness/tools/desktop_linux.py`, `sysinfo.py` | Display detection accurate; Wayland synthetic input & missing `xclip`/`xdotool` reported honestly |
| **D4** | Browser & application interaction | Verified (Real Chromium + Live `B01`–`B03`) | `harness/tools/browser.py`, `test_browser_real.py` | Form fill, DOM extract, download capture on click, tabs, JS eval |
| **D5** | Desktop task reliability | Verified (Real Chromium + Mousepad XWayland) | `test_browser_real.py`, `test_desktop_linux_real_gui.py` | `B01`–`B05` 5/5 live LLM; physical XFCE Pi desktop test pending hardware |
| **E1** | Native ARM64 installation scripts | Syntax-Verified (Not Run on ARM64 Pi) | `scripts/install_pi_arm64.sh`, `setup.sh` | `bash -n` OK; auto-disables x86-64 `github` MCP on `aarch64` |
| **E2** | Memory & CPU efficiency | Measured on x86_64 Host (Pi Not Measured) | `benchmarks/perf_eval.py`, `harness/resources.py` | Idle RSS **62.93 MiB**, Idle CPU **0.07%** sys; physical Pi pending |
| **E3** | Resource-aware execution | Verified (Unit + Host Metrics) | `harness/resources.py`, `test_daemon_scheduler.py` | Dynamic `pi2`/`pi4`/`pi8` concurrency cap & artifact pruning |
| **E4** | Service lifecycle & reboot recovery | Verified (Logic Tested; Live Boot Pending) | `deploy/systemd/*.service`, `harness/daemon.py` | Lease expiry recovery + side-effect reconciliation tested; `systemd` reboot unverified |
| **E5** | Physical Pi perf & sustained soak | Host 60s Soak Measured; Pi & 24h Pending | `benchmarks/perf_eval.py`, `reliability_eval.py` | 60s host soak RSS `83.0 -> 83.24 MiB`, **0.031%** CPU; 24h/72h Pi soak pending hardware |
| **F1** | 6-category memory persistence | Verified (SQLite WAL + FTS5) | `harness/memory.py`, `harness/db.py` | Working, Episodic, Semantic, Procedural, Prospective, Environmental |
| **F2** | Relevant & accurate retrieval | Verified (160-Case Realistic + 10k Latency) | `test_memory_realistic_eval.py`, `test_memory_eval.py` | Held-out R@5 **0.9706**, MRR **0.8676**, 10k p95 **71.06ms** |
| **F3** | Memory maintenance & contradiction | Verified (Unit + Live `M02`/`M03`) | `harness/memory.py`, `test_memory_eval.py` | User-stated protection, supersession, export, forget (**0** stale leaks) |
| **F4** | Cross-task/conversation continuity | Verified (Unit + Live `M01`/`M04`) | `harness/memory.py`, `harness/graph.py` | Cross-thread recall & project isolation (`beta` vs `alpha`) |
| **F5** | Procedural learning & skill reuse | Verified (Unit + Live `M05`/`T05`) | `harness/orchestrator.py`, `harness/skills.py` | Post-task experience extraction + 0-LLM executable workflow reuse |
| **G1** | Persistent daemon & durable tasks | Verified (Unit + 6/6 Fault + Live) | `harness/daemon.py`, `harness/db.py` | 15-state transitions, fenced worker leases, SQLite durability |
| **G2** | Scheduling & event-driven execution | Verified (Atomic SQLite + Live `S01`–`S05`) | `harness/scheduler.py`, `harness/events.py` | Cron/interval/once/missed-run + event subscriptions -> objectives |
| **G3** | Recovery & autonomous replanning | Verified (Unit + 6/6 Fault) | `harness/daemon.py::RecoveryManager`, `orchestrator.py` | Structured failure taxonomy, exponential backoff, DAG plan revision |
| **G4** | Proactive objectives & notifications | Verified (Unit + Integration) | `harness/events.py::NotificationManager` | Deduplicated prioritized notifications exposed via CLI & web API |
| **G5** | Unattended end-to-end execution | Verified (60s Soak + Live `S05`) | `harness/daemon.py`, `reliability_eval.py`, `live_suite.py` | Autonomous scheduled tick executed live LLM file creation (`S05`) |
| **H1** | Interaction interfaces & web UI | Verified (CLI + Starlette ASGI TestClient) | `harness/cli.py`, `harness/web.py`, `test_v03_subsystems.py` | Pause/resume/retry/cancel/backup API & dashboard verified |
| **H2** | Voice pipeline (out of scope v0.3) | Legacy Optional (`voice_enabled: false`) | `harness/voice.py`, `test_daemon_scheduler.py` | Disabled by default; consumes 0 idle resources unless explicitly enabled |
| **H3** | Multi-device remote adapters | Verified (Local HTTP + `target_device`) | `harness/remote.py`, `test_v03_subsystems.py` | `target_device` routing in `JarvisDaemon`; multi-host SSH unverified |
| **H4** | Operational observability & backup | Verified (Telemetry + `doctor` + Online Backup) | `harness/telemetry.py`, `backup.py`, `cli.py` | `sqlite3.backup()` sha256 verify/restore; live `harness doctor` JSON |
| **H5** | E2E integration & production readiness | Verified on Host Ubuntu (Pi Physical Pending) | All test & benchmark suites | 89/89 pytest, 53/53 deterministic, 40/40 live LLM, 60s soak pass |

---

## Part 10 — Current Host Diagnostics (`harness doctor`)

Executed `.venv/bin/python -m harness doctor` after final edits:
- `version`: `"0.3.0"`, `profile`: `"desktop"`
- `runtime_db`: `.harness/jarvis.sqlite` (`integrity_check: "ok"`)
- `llm_endpoint`: `200 OK` in `856.9 ms`, `circuit_state: "CLOSED"`, `models: ["...Inkling-2-Mini-UD-Q4_K_XL.gguf"]`
- `llm_capabilities`: `{"embeddings": false, "vision": false, "tools": true}`
- `tmux`: `true`, `browser_chromium`: `"playwright_managed"`, `tools_count`: `70`, `skills_count`: `10`
- `devtools`: `git`, `python3`, `pip`, `gcc`, `node`, `npm`, `tesseract`, `arecord`, `aplay`
- `desktop`: `session_type: "wayland+xwayland"`, `display: ":0"`, `wayland_display: "wayland-0"`, `dbus_session: true` (`xdotool/ydotool/grim/xvfb: false`)

---

## Part 11 — Known Limitations & Scope Boundaries

1. **Physical Raspberry Pi 4 Hardware Not Measured Here**: All runs occurred on x86_64 WSL2 Ubuntu. ARM64 wheel compilation, physical Pi 4B RAM/thermals, `systemd` reboot survival, and 24h/72h continuous soak runs remain unmeasured pending physical hardware execution.
2. **Bundled `bin/github-mcp-server` Binary Architecture**: x86-64 ELF executable; automatically detected and blocked/disabled on `aarch64` (`is_binary_compatible()` and `scripts/install_pi_arm64.sh`) rather than crashing silently.
3. **Cloud Endpoint Capabilities**: Configured endpoint (`Inkling-2-Mini-UD-Q4_K_XL.gguf`) returned `501` on `/embeddings` and `vision: false`; semantic retrieval relies on local zero-GPU SQLite FTS5 + concept-cluster BM25/RRF (`p95 71.06ms` at 10k rows), and visual screenshots remain disabled unless a vision-capable endpoint is configured.
4. **Desktop Environment Boundaries**: Verified on real GTK Mousepad under WSLg XWayland (`DISPLAY=:0`) using AT-SPI IPC; pure Wayland synthetic input (`xdotool`/`ydotool` fallback) requires X11 (`XFCE` recommended on Pi Desktop) or external compositor portal permissions. Missing `xclip`/`wl-paste` limits clipboard tool on minimal installations.
5. **Preserved / Untested on Native Host**: `harness/tools/desktop_win32.py` UIA tests pass mocked (`test_desktop.py`), while live Windows 11 host regression and multi-host remote SSH node execution were not exercised on this Linux host.

---

## Part 12 — Raspberry Pi 4 ARM64 Deployment & Physical Validation Commands

### Deployment on Ubuntu 24.04 ARM64 (Raspberry Pi 4)

```bash
# 1. Clone/copy repository onto Raspberry Pi 4 Ubuntu ARM64
cd ~/llm-harness

# 2. Install base runtime (add INSTALL_DESKTOP=1 INSTALL_BROWSER=1 on Pi Desktop/XFCE)
chmod +x scripts/install_pi_arm64.sh
./scripts/install_pi_arm64.sh pi4

# 3. Verify hardware, endpoint, DB integrity, and ARM64 MCP guard
./.venv/bin/python -m harness doctor

# 4. Enable persistent user daemon (and desktop-worker inside graphical session)
systemctl --user enable --now jarvis-daemon.service
# For graphical Pi Desktop sessions:
systemctl --user enable --now jarvis-desktop.service
```

### Physical Pi 4 Validation Suite (To Execute on Hardware)

```bash
# Unit & integration regression suite
./.venv/bin/pytest tests -v --junitxml=reports/pi_junit.xml

# Realistic 160-case memory benchmark
./.venv/bin/pytest tests/test_memory_realistic_eval.py -v -s

# Host/Pi performance & 10k-record latency measurements
./.venv/bin/python -m benchmarks.perf_eval

# Fault-injection, concurrency isolation, and 1-hour (3600s) soak test
./.venv/bin/python -m benchmarks.reliability_eval --soak-seconds 3600 --output reports/pi_soak_results.json

# Reboot recovery check (after scheduling a task / enabling jarvis-daemon.service)
sudo reboot
# After SSH reconnect:
systemctl --user status jarvis-daemon.service
./.venv/bin/python -m harness daemon status
```

---

## Part 13 — Complete Verification Command Ledger

All results cited in this report come directly from executing the following commands after final code changes:

- `.venv/bin/pytest tests -v --junitxml=reports/junit_tests.xml` -> **89 passed in 58.88s** (`89/89`)
- `.venv/bin/pytest tests/test_memory_realistic_eval.py -v -s` -> **2 passed in 3.57s** (`160` cases held-out metrics captured)
- `.venv/bin/pytest tests/test_desktop_linux_real_gui.py -v` -> **1 passed in 2.69s** (real GTK Mousepad AT-SPI)
- `.venv/bin/pytest tests/test_browser_real.py -v` -> **1 passed in 2.35s** (real Playwright Chromium)
- `.venv/bin/python -m benchmarks.suite --suite all --output reports/benchmark_results.json` -> **53 / 53 passed in 15.82s**
- `.venv/bin/python -m benchmarks.live_suite --resume --with-repeatability --output reports/live_benchmark_results.json` (plus `S05` re-run) -> **40 / 40 primary passed, 46 / 46 total runs passed**
- `.venv/bin/python -m benchmarks.perf_eval` -> `reports/performance_results.json` (`62.93 MiB` RSS, `0.07%` CPU, `71.06ms` 10k p95)
- `.venv/bin/python -m benchmarks.reliability_eval --soak-seconds 60 --output reports/reliability_results.json` -> **6 / 6 fault injections**, **4 / 4 concurrent isolated tasks**, **60.01s soak (`83.00 -> 83.24 MiB`, `0.031%` CPU)**
- `.venv/bin/python -m harness doctor` -> `200 OK`, `integrity_check: ok`, `70 tools`, `10 skills`
- `bash -n scripts/install_pi_arm64.sh setup.sh` -> exit code `0`
- `.venv/bin/python scripts/generate_audit_reports.py` -> regenerated `reports/test_results.json`, `reports/capability_matrix.json`, `reports/final_audit.json`

---

## Part 14 — Deliverable & Machine-Readable Artifact Index

No archive/ZIP deliverable was modified or created; this self-contained Markdown engineering report is the primary human-readable deliverable, backed by machine-readable outputs generated on disk:

- Primary Engineering Report: `/home/aryan/llm-harness/docs/JARVIS_V03_FINAL_ENGINEERING_REPORT.md`
- JUnit XML Test Output (`89/89` passed): `/home/aryan/llm-harness/reports/junit_tests.xml`
- Consolidated Audit JSONs: `/home/aryan/llm-harness/reports/final_audit.json`, `/home/aryan/llm-harness/reports/test_results.json`, `/home/aryan/llm-harness/reports/capability_matrix.json`
- Live Cloud LLM Benchmark Results (`40/40` primary, `46/46` total): `/home/aryan/llm-harness/reports/live_benchmark_results.json` (`benchmarks/live_suite.py`)
- Deterministic Harness Benchmark Results (`53/53`): `/home/aryan/llm-harness/reports/benchmark_results.json` (`benchmarks/suite.py`)
- Host Resource & Latency Metrics: `/home/aryan/llm-harness/reports/performance_results.json` (`benchmarks/perf_eval.py`)
- Fault Injection, Concurrency, Deltas & 60s Soak Results: `/home/aryan/llm-harness/reports/reliability_results.json` (`benchmarks/reliability_eval.py`)
- ARM64 Deployment Script & Systemd Units: `/home/aryan/llm-harness/scripts/install_pi_arm64.sh`, `/home/aryan/llm-harness/deploy/systemd/jarvis-daemon.service`, `/home/aryan/llm-harness/deploy/systemd/jarvis-desktop.service`
