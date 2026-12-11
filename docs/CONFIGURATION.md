# Configuration Reference (`harness/config.py`)

Settings are loaded from `harness.config.json` in `EXTENSION_ROOT` and overridden by `HARNESS_*` environment variables.

| Key | Env Var | Default | Notes |
|---|---|---|---|
| `base_url` | `HARNESS_LLM_BASE_URL` | `http://127.0.0.1:8000/v1` | OpenAI-compatible endpoint |
| `model` | `HARNESS_LLM_MODEL` | `local-model` | Model ID |
| `api_key` | `HARNESS_LLM_API_KEY` | `not-needed` | Bearer API key |
| `deployment_profile` | `HARNESS_PROFILE` | `auto` | `auto`, `pi2`, `pi4`, `pi8`, `desktop` |
| `max_steps` | `HARNESS_MAX_STEPS` | `80` | Max graph turns per run |
| `context_budget_chars` | `HARNESS_CONTEXT_BUDGET` | profile-dependent | Prompt character cap |
| `context_window_tokens` | `HARNESS_CONTEXT_WINDOW_TOKENS` | `32768` | Model context window limit |
| `llm_timeout` | `HARNESS_LLM_TIMEOUT` | `180` | Request timeout seconds |
| `llm_max_retries` | `HARNESS_LLM_MAX_RETRIES` | `3` | Retry count with jitter |
| `dynamic_tool_discovery` | `HARNESS_DYNAMIC_TOOL_DISCOVERY` | `false` | Send core+activated tools only |
| `desktop_vision` | `HARNESS_DESKTOP_VISION` | `false` | Enable screenshot fallback |
| `daemon_host` / `daemon_port` | `HARNESS_DAEMON_HOST` / `_PORT` | `127.0.0.1:8765` | Web dashboard bind address |
| `max_concurrent_tasks` | `HARNESS_MAX_CONCURRENT_TASKS` | profile-dependent | Daemon worker concurrency |
| `browser_idle_close_seconds` | `HARNESS_BROWSER_IDLE_CLOSE_SECONDS` | profile-dependent | Close idle Chromium |
| `artifact_quota_mb` | `HARNESS_ARTIFACT_QUOTA_MB` | profile-dependent | Spilled output/log cap |
| `timezone` | `HARNESS_TIMEZONE` | `local` | Scheduler timezone |
| `runtime_db` | `HARNESS_RUNTIME_DB` | `.harness/jarvis.sqlite` | Installation-level SQLite DB |
| `role_models` | `HARNESS_ROLE_MODELS` | `{}` | Per-role model/effort overrides |
| `fallback_providers` | `HARNESS_FALLBACK_PROVIDERS` | `[]` | Ordered fallback endpoints |
| `llm_capabilities` | `HARNESS_LLM_CAPABILITIES` | `{}` | Capability overrides |
