"""Tool registry: manages all LangChain tools (builtin + plugin + MCP + created)."""
from __future__ import annotations
from typing import Any
from langchain_core.tools import StructuredTool

class ToolRegistry:
    def __init__(self):
        self._schemas = None
        self._tools: dict[str, StructuredTool] = {}

    def register(self, tool: StructuredTool):
        if not isinstance(tool, StructuredTool):
            raise TypeError(f"expected StructuredTool, got {type(tool)}")
        if tool.name in self._tools:
            raise ValueError(f"Tool name already registered: {tool.name}")
        self._schemas = None
        self._tools[tool.name] = tool
        return tool

    def unregister(self, name: str):
        self._schemas = None
        self._tools.pop(name, None)

    def get(self, name: str) -> StructuredTool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def all(self) -> list[StructuredTool]:
        return list(self._tools.values())

    def filtered(self, names: list[str]) -> list[StructuredTool]:
        return [self._tools[n] for n in names if n in self._tools]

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

    @staticmethod
    def _schema_for(tool):
        schema = tool.args_schema
        if schema is None:
            return {"type": "object", "properties": {}}
        if isinstance(schema, dict):
            # Already a JSON schema dict (e.g. MCP tools)
            if "type" not in schema:
                schema = {"type": "object", **schema}
            return schema
        # Pydantic model
        schema = schema.model_json_schema()
        # Pydantic display titles duplicate names already present on the wire.
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            if isinstance(prop, dict):
                prop.pop("title", None)
        return schema

    def as_openai_tools_for(self, names: list[str]) -> list[dict]:
        return [x for x in self.as_openai_tools() if x["function"]["name"] in set(names)]
