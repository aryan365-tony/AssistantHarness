"""MCP integration: connect to MCP servers and wrap their tools as LangChain tools."""
from __future__ import annotations
import json, re
from pathlib import Path

class MCPManager:
    def __init__(self, config, registry):
        self.config = config
        self.registry = registry
        self._sessions = []  # list of (name, session, cm_stack)
        self.loaded = []

    async def load(self, config_path=None):
        config_path = Path(config_path) if config_path else (self.config.EXTENSION_ROOT / ".mcp.json")
        if not config_path.exists():
            return []
        try:
            data = json.loads(config_path.read_text())
        except Exception as e:
            print(f"Error reading MCP config {config_path}: {e}")
            return []
        servers = data.get("mcpServers", data)
        for name, spec in servers.items():
            try:
                await self._connect(name, spec)
            except Exception as e:
                print(f"MCP server '{name}' failed to connect: {type(e).__name__}: {e}")
        return self.loaded

    async def _connect(self, name, spec):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamablehttp_client
        from langchain_mcp_adapters.tools import load_mcp_tools

        cm_stack = []
        session_cm = None
        session = None
        url = spec.get("url")
        if url:
            transport = spec.get("transport", "http")
            if transport == "sse" or url.rstrip("/").endswith("/sse"):
                cm = sse_client(url)
                read, write = await cm.__aenter__()
                cm_stack.append(cm)
            else:
                cm = streamablehttp_client(url)
                read, write, _ = await cm.__aenter__()
                cm_stack.append(cm)
        else:
            root = self.config.EXTENSION_ROOT
            args = []
            for a in spec.get("args", []):
                p = Path(a)
                if not p.is_absolute() and not a.startswith("-"):
                    # resolve relative paths (e.g. server scripts) against the project root
                    if (root / a).exists():
                        a = str(root / a)
                args.append(a)
            command = spec["command"]
            # Use the same interpreter that runs the harness for bare python commands
            if command in ("python", "python3", "py"):
                import sys
                command = sys.executable
            params = StdioServerParameters(
                command=command,
                args=args,
                env=spec.get("env"),
            )
            cm = stdio_client(params)
            read, write = await cm.__aenter__()
            cm_stack.append(cm)
        session_cm = ClientSession(read, write)
        session = await session_cm.__aenter__()
        cm_stack.append(session_cm)
        await session.initialize()
        tools = await load_mcp_tools(session, server_name=name, tool_name_prefix=True)
        for t in tools:
            # sanitize tool name for OpenAI function schema
            t.name = re.sub(r"[^a-zA-Z0-9_]", "_", t.name)
            self.registry.register(t)
        self._sessions.append((name, session, cm_stack))
        self.loaded.append({"name": name, "tools": [t.name for t in tools]})

    async def close(self):
        for name, session, cm_stack in reversed(self._sessions):
            try:
                for cm in reversed(cm_stack):
                    try:
                        await cm.__aexit__(None, None, None)
                    except Exception:
                        pass
            except Exception:
                pass
        self._sessions = []

    def tool_names(self):
        return [t for s in self.loaded for t in s["tools"]]
