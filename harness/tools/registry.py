"""Unified capability & tool registry with structured metadata, envelopes, and discovery."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field


@dataclass
class ToolMetadata:
    name: str
    version: str = "1.0.0"
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    output_schema: dict[str, Any] = field(default_factory=lambda: {"type": "string"})
    platforms: tuple[str, ...] = ("linux", "win32", "darwin")
    dependencies: tuple[str, ...] = ()
    category: str = "general"
    resource_tier: str = "light"        # light | medium | heavy
    timeout_seconds: int = 120
    concurrency: str = "parallel_safe"  # parallel_safe | serialized | exclusive
    retryable: bool = False
    operations: tuple[str, ...] = ()
    verification_method: str = ""
    source: str = "builtin"             # builtin | plugin | mcp | created

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["platforms"] = list(self.platforms)
        d["dependencies"] = list(self.dependencies)
        d["operations"] = list(self.operations)
        return d


@dataclass
class ToolResultEnvelope:
    execution_id: str
    tool_name: str
    status: str                  # ok | error | timeout | skipped
    output: str
    error: str = ""
    duration: float = 0.0
    artifacts: list[str] = field(default_factory=list)
    observations: dict[str, Any] = field(default_factory=dict)
    retryability: str = "none"   # none | safe | reconcile_first
    verification_result: str = "unverified"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


CORE_TOOL_NAMES = frozenset({
    "terminal", "terminal_session", "terminal_jobs",
    "read_file", "write_file", "edit_file", "list_dir", "glob_files", "grep_files",
    "web_search", "fetch_url", "manage_todo", "spawn_agent",
    "discover_tools", "activate_tools",
    "memory_search", "memory_save",
    "schedule_list", "schedule_create",
    "system_inspect",
    "desktop_observe", "desktop_act", "desktop_windows", "desktop_focus_window",
    "browser_navigate", "browser_inspect", "browser_act",
})


class ToolRegistry:
    def __init__(self):
        self._schemas: list[dict] | None = None
        self._tools: dict[str, StructuredTool] = {}
        self._metadata: dict[str, ToolMetadata] = {}
        self.activated_tools: set[str] = set()

    def register(self, tool: StructuredTool, metadata: ToolMetadata | None = None, *, replace: bool = False):
        if not isinstance(tool, StructuredTool):
            raise TypeError(f"expected StructuredTool, got {type(tool)}")
        if tool.name in self._tools and not replace:
            raise ValueError(f"Tool name already registered: {tool.name}")
        self._schemas = None
        self._tools[tool.name] = tool
        if metadata is None:
            metadata = ToolMetadata(
                name=tool.name,
                description=tool.description or "",
                input_schema=self._schema_for(tool),
                category=self._infer_category(tool.name),
            )
        elif not metadata.input_schema:
            metadata.input_schema = self._schema_for(tool)
        self._metadata[tool.name] = metadata
        return tool

    @staticmethod
    def _infer_category(name: str) -> str:
        if name.startswith("desktop_"):
            return "desktop"
        if name.startswith("browser_"):
            return "browser"
        if name.startswith("memory_"):
            return "memory"
        if name.startswith("schedule_"):
            return "schedule"
        if name.startswith("terminal"):
            return "terminal"
        if name in {"read_file", "write_file", "edit_file", "list_dir", "glob_files", "grep_files"}:
            return "filesystem"
        if name in {"web_search", "fetch_url", "deep_research", "research"}:
            return "research"
        return "general"

    def unregister(self, name: str):
        self._schemas = None
        self._tools.pop(name, None)
        self._metadata.pop(name, None)
        self.activated_tools.discard(name)

    def get(self, name: str) -> StructuredTool | None:
        return self._tools.get(name)

    def metadata_for(self, name: str) -> ToolMetadata | None:
        return self._metadata.get(name)

    def all_metadata(self) -> list[ToolMetadata]:
        return [self._metadata[n] for n in self._tools if n in self._metadata]

    def names(self) -> list[str]:
        return list(self._tools)

    def all(self) -> list[StructuredTool]:
        return list(self._tools.values())

    def filtered(self, names: list[str]) -> list[StructuredTool]:
        return [self._tools[n] for n in names if n in self._tools]

    def search(self, query: str = "", category: str | None = None, limit: int = 15) -> list[ToolMetadata]:
        q_terms = [t for t in (query or "").lower().split() if t]
        scored: list[tuple[int, ToolMetadata]] = []
        for meta in self.all_metadata():
            if category and meta.category != category:
                continue
            hay = f"{meta.name} {meta.description} {meta.category} {' '.join(meta.operations)}".lower()
            if not q_terms:
                scored.append((1, meta))
                continue
            score = sum(3 if t in meta.name.lower() else (1 if t in hay else 0) for t in q_terms)
            if score > 0:
                scored.append((score, meta))
        scored.sort(key=lambda item: (-item[0], item[1].name))
        return [m for _, m in scored[:limit]]

    def activate(self, names: list[str]) -> list[str]:
        activated = []
        for n in names:
            if n in self._tools:
                self.activated_tools.add(n)
                activated.append(n)
        return activated

    def as_openai_tools(self) -> list[dict]:
        if self._schemas is not None:
            return self._schemas
        out = []
        for t in self._tools.values():
            try:
                schema = self._schema_for(t)
            except Exception:
                schema = {"type": "object", "properties": {}}
            out.append({"type": "function", "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": schema,
            }})
        self._schemas = out
        return out

    def active_openai_tools(self) -> list[dict]:
        """Return core + dynamically activated tool schemas to avoid sending huge tool lists every turn."""
        allowed = CORE_TOOL_NAMES | self.activated_tools
        return [s for s in self.as_openai_tools() if s["function"]["name"] in allowed]

    @staticmethod
    def _schema_for(tool):
        schema = tool.args_schema
        if schema is None:
            return {"type": "object", "properties": {}}
        if isinstance(schema, dict):
            if "type" not in schema:
                schema = {"type": "object", **schema}
            return schema
        schema = schema.model_json_schema()
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            if isinstance(prop, dict):
                prop.pop("title", None)
        return schema

    def as_openai_tools_for(self, names: list[str]) -> list[dict]:
        allowed = set(names) | self.activated_tools
        return [x for x in self.as_openai_tools() if x["function"]["name"] in allowed]


class DiscoverToolsArgs(BaseModel):
    query: str = Field(default="", description="Keywords describing the needed capability.")
    category: str | None = Field(default=None, description="Optional category filter.")
    limit: int = Field(default=12, ge=1, le=50)


class ActivateToolsArgs(BaseModel):
    names: list[str] = Field(description="Exact tool names returned by discover_tools to activate.")


def make_discovery_tools(registry: ToolRegistry) -> list[StructuredTool]:
    def discover_tools(query: str = "", category: str | None = None, limit: int = 12) -> str:
        matches = registry.search(query=query, category=category, limit=limit)
        if not matches:
            return "No matching tools found in registry."
        lines = []
        for m in matches:
            active = "active" if (m.name in CORE_TOOL_NAMES or m.name in registry.activated_tools) else "deferred"
            lines.append(f"- {m.name} [{m.category}, v{m.version}, {active}]: {m.description[:140]}")
        return "\n".join(lines)

    def activate_tools(names: list[str]) -> str:
        done = registry.activate(names)
        missing = [n for n in names if n not in done]
        return json.dumps({"activated": done, "not_found": missing})

    return [
        StructuredTool.from_function(
            func=discover_tools,
            name="discover_tools",
            description="Search all registered builtin, plugin, MCP, and custom tools by capability or category.",
            args_schema=DiscoverToolsArgs,
        ),
        StructuredTool.from_function(
            func=activate_tools,
            name="activate_tools",
            description="Activate deferred tools returned by discover_tools for subsequent turns.",
            args_schema=ActivateToolsArgs,
        ),
    ]
