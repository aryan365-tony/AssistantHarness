# LLM Harness (Claude-Code-like)

An autonomous, multi-agent coding harness built on **LangGraph + LangChain** with:

- **Live thinking / reasoning** streamed to the terminal
- **Tools** - terminal (unrestricted shell), filesystem, web search, todos, meta-tool
- **MCP** - connect to any MCP server (stdio / SSE / HTTP) and use its tools
- **Plugins** - drop-in `.py` files in `plugins/` that register new tools
- **Meta-tool** - the LLM can author its own tools (`create_tool`), persisted to `tools_registry/`
- **Sub-agents** - `spawn_agent` delegates to specialized agents: `coder`, `explorer`, `researcher`, `reviewer`, `planner`
- **Deep web search** - `web_search`, `fetch_url`, `deep_research` (DuckDuckGo + trafilatura/BeautifulSoup)
- **Long-horizon tasks** - todo tracking, SQLite checkpoints, resume by thread id

## Quick start

From the extracted harness folder, run `python -m pip install -e .` using your Python environment.
Set the URL and model ID in `harness.config.json` to your running OpenAI-compatible server.
It must support streaming chat completions and tool calls. The bundled values refer to the exporting machine.
From the folder you want to work in, start the assistant:

```sh
python -m harness
```

Type a request in plain language, for example “Read the project README and tell me how to run it.”
Follow up with “Try it and explain any errors.” Replies stream as they arrive. In a terminal, Enter sends, Alt+Enter adds a line, and the up arrow recalls input. Close the chat with
`/exit`. Starting it again from the same folder restores the conversation. Use `/new` for a
separate chat, `/history` to review messages, `/tools` to see connected capabilities, or
`/continue` to resume unfinished work. To reopen an older chat by ID, run
`python -m harness chat --thread-id CHAT_ID`. The model can act through the tools installed here.
External accounts need an appropriate connected service.

For a one-shot coding task:

```sh
python -m harness run "Fix the failing tests and run them" --thread-id fix-tests
```

Resume from the same working directory with `python -m harness resume --thread-id fix-tests`.
Each run prints its thread ID before loading tools. The turn limit pauses work after the last tool
batch, with a fresh turn budget on resume. SQLite checkpoints cover the orchestrator's graph nodes.
If the process dies during a batch, inspect its side effects before resuming because that batch can replay.
Sub-agent calls restart if interrupted mid-call. Chat history is saved locally in the workspace checkpoint database.

Independent repository reads and explorer calls can run in batches of four. Writes, shell commands
and other roles run in order. Reasoning display follows the main assistant while explorers run concurrently.
For multi-stage tasks the agents share the current thread's todo list. Install-level provider
configuration, plugins and MCP definitions come from the extracted harness directory.

## Requirements

- Python 3.10+
- An OpenAI-compatible endpoint (no API key required by default)

## Setup

```bash
unzip llm-harness.zip
cd llm-harness
./setup.sh            # creates .venv and installs the harness
```

Or manually:

```bash
python3 -m venv .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -e .
```

## Configuration

Edit `harness.config.json`:

```json
{
  "base_url": "https://your-endpoint/v1",
  "model": "your-model-id",
  "api_key": "not-needed"
}
```

Everything can also be overridden with environment variables:

| Env var | Purpose |
| --- | --- |
| `HARNESS_LLM_BASE_URL` | OpenAI-compatible base URL |
| `HARNESS_LLM_MODEL` | model id served by the endpoint |
| `HARNESS_LLM_API_KEY` | API key (default `not-needed`) |
| `HARNESS_MAX_STEPS` | max steps per run (default 80) |
| `HARNESS_TERMINAL_TIMEOUT` | seconds per terminal command (default 600) |
| `HARNESS_MAX_TOOL_OUTPUT` | max chars of tool output kept (default 20000) |
| `HARNESS_CONTEXT_BUDGET` | max chars of conversation kept (default 70000) |
| `HARNESS_SUB_AGENT_MAX_STEPS` | max steps per sub-agent (default 30) |
| `HARNESS_SHOW_REASONING` | `0` to disable reasoning display |
| `HARNESS_STREAM_REASONING` | `0` to disable streaming reasoning |
| `HARNESS_MAX_TOKENS` | max tokens per LLM call (default 8192) |
| `HARNESS_TEMPERATURE` | sampling temperature (default 0.7) |

> **Note:** `harness.config.json` ships with the model id from the machine it was
> exported from. On a new machine, edit `model` (or set `HARNESS_LLM_MODEL`) to the
> model id your endpoint serves.

## Usage

```bash
# run a task
./.venv/bin/harness run "create a hello world python script and run it"

# interactive chat
./.venv/bin/harness chat

# resume a previous run (thread id printed at the start of a run)
./.venv/bin/harness resume --thread-id <thread-id>

# list tools / plugins / MCP servers / config
./.venv/bin/harness tools
./.venv/bin/harness plugins
./.venv/bin/harness mcp
./.venv/bin/harness config
```

The `harness` command is also available as `python -m harness`.

## MCP servers

Add servers to `.mcp.json` (same format as Claude Code):

```json
{
  "mcpServers": {
    "my_server": {
      "command": "python3",
      "args": ["mcp_servers/my_server.py"]
    },
    "remote_server": {
      "url": "https://example.com/mcp",
      "transport": "http"
    }
  }
}
```

- `command`/`args` -> stdio transport (relative args are resolved against the project root)
- `url` (+ optional `transport`: `http` or `sse`) -> remote transport

The bundled `mcp_servers/echo_server.py` is a minimal example (`echo`, `add`).

## Plugins

Drop a `.py` file into `plugins/`. It must define:

```python
def register(registry, ctx):
    registry.register(my_tool)
```

Optionally define `PLUGIN_INFO = {"name": ..., "description": ...}`.
The bundled `plugins/test_plugin.py` is an example.

## Meta-tool (self-created tools)

The LLM can call `create_tool` to author a new tool. The tool is persisted to
`tools_registry/<name>.py` and loaded on the next run. The bundled
`tools_registry/word_count.py` is an example.

## Safety

Terminal commands are **unrestricted** (`shell=True`, no sandbox). Use a disposable container for untrusted tasks. Commands inherit your process permissions.

## Layout

```
harness/            the harness package (graph, agents, tools, MCP, plugins)
harness.config.json configuration
.mcp.json           MCP server definitions
plugins/            drop-in plugin .py files
mcp_servers/        example MCP server(s)
tools_registry/     LLM-created tools (auto-persisted)
.harness/           runtime state (checkpoints, todos) - created on first run
```

### Kaggle latency and display
The default model view targets 32,000 characters with up to 6,000 characters per tool result. Increase these settings for large tasks. The UI shows time to first answer text (including model thinking) and individual tool durations. The Thinking panel displays the latest 1,800 characters of reasoning when the endpoint streams a reasoning_content or reasoning string. The bundled demonstration MCP server is opt-in: copy .mcp.example.json to .mcp.json to enable it. Existing configured servers still load normally.

### Inkling on Kaggle (one llama.cpp slot)

The configured model file in your notebook is Inkling-2-Mini-UD-Q4_K_XL.gguf.
Add `"--alias", "inkling-mini",` to your existing launch argument list and restart the server.
Alternatively set HARNESS_LLM_MODEL to the exact ID returned by your endpoint's /v1/models.
Keep your active tunnel URL in HARNESS_LLM_BASE_URL (including /v1).
The harness sends temperature 1.0 and the Inkling Jinja template argument reasoning_effort=low.
Sampling filters, GPU split, context and batch settings continue to use your server flags.
Type /effort minimal for shorter routine work, /effort medium for harder debugging, or
/effort server to omit the template override. The command applies to subsequent calls in
this process. Set reasoning_effort in harness.config.json for a persistent preference.
Effort is a model hint. Its effect depends on the embedded template and llama.cpp build.
Compare low and medium on the same task in fresh chats; record time to first tool,
total wall time, and whether tests pass. If your build exposes /apply-template,
compare the rendered prompts with different chat_template_kwargs before timing.

### Single-slot interactive tuning

For a first comparison use the same running server. Client profiles request a separate thinking
budget of 128 / 256 / 1024 / 2048 tokens for minimal / low / medium / high effort. The final
output ceiling stays at 8192. Set HARNESS_THINKING_BUDGET=0 to omit the budget while keeping
the template hint. /effort server omits llama.cpp-specific overrides. Budget enforcement
depends on the server build and recognized model reasoning delimiters. Leave any server-side
reasoning budget unset when testing per-request budgets.

The client requests temperature 1, top_p 1, top_k 0, min_p 0, neutral repeat/presence/frequency
penalties and prompt caching. For a second, independent Kaggle experiment, change the notebook
from -c 262144 -b 256 -ub 64 to -c 32768 -b 512 -ub 128. Keep -np 1, Jinja, GPU offload,
GPU split, Flash Attention and the projector as in your working setup. This candidate reduces
context headroom; restore the larger context for jobs requiring it. If allocation fails,
restore the original batch sizes. Leave KV precision alone for the initial comparison.

Run python benchmarks/agent_task.py from the extracted directory with the active harness installed
and your normal endpoint configured. Repeat with the baseline harness installed in a separate
environment against the same warmed server. Compare pass counts and median successful wall time;
three successful runs in each profile are needed for a meaningful speed comparison on this fixture.

### Research and long sessions

Ask “Use research to compare these options with sources.” The research plugin saves its report,
source text and evidence index under .harness/research. Quote matching establishes that a passage
appears in a fetched page; evaluating whether it supports a conclusion still takes judgment.
Large tool results have a bounded preview and a local output path. Context compaction keeps
recent complete exchanges and a short ledger of older actions. The turn budget still applies.
