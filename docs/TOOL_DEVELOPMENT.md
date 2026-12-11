# Tool, Skill, Plugin & MCP Development

## Universal Tool Registry (`harness/tools/registry.py`)

Every tool registered in `ToolRegistry` carries `ToolMetadata` (name, version, description, schemas, platforms, dependencies, category, resource_tier, timeout_seconds, concurrency, retryable, operations, verification_method, source).

When `dynamic_tool_discovery` is enabled in config, `active_openai_tools()` sends `CORE_TOOL_NAMES` + dynamically activated tools while `discover_tools` and `activate_tools` expose the full registry on demand.

## Meta-Tool Lifecycle (`harness/tools/meta_tool.py`)

`create_tool` performs:
1. Name/schema/dependency checks (`importlib.util.find_spec`).
2. Syntax compilation check.
3. Staging under `tools_registry/.versions/<name>/v<N>.py` and executing `test_code` via `pytest` (or import/schema smoke check) **before** activating.
4. Rollback via `manage_tool(action="rollback", name=..., version=...)`.

## Persistent Skill Library (`harness/skills.py`)

`SkillLibrary` scans `skills/*/SKILL.md` and workspace `.harness/skills/*/SKILL.md`, recording execution counts, success rates, durations, and failure patterns in `skills_metrics`. Candidate improvements can be saved as `SKILL.candidate.md` (`candidate=True`) without overwriting active working skills.

## MCP & Plugins (`harness/mcp_client.py`, `harness/plugins.py`)

- `MCPManager` supports per-server timeouts, `disabled: true`, `reconnect(name)` with exponential backoff, health tracking (`mcp.health`), and collision-safe tool naming.
- `reload_plugins(ctx)` cleanly unloads and recompiles plugins from `plugins/*.py`.
