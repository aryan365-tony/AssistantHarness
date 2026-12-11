"""MCP integration: ELF architecture check (ARM64 safety), timeouts, health tracking, reconnect."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import struct
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from .tools.registry import ToolMetadata


def detect_elf_arch(binary_path: Path) -> str | None:
    """Inspect ELF header e_machine without executing an incompatible binary."""
    if not binary_path.exists() or not binary_path.is_file():
        return None
    try:
        hdr = binary_path.read_bytes()[:20]
    except OSError:
        return None
    if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
        return None
    endian = "<" if hdr[5] == 1 else ">"
    e_machine = struct.unpack(endian + "H", hdr[18:20])[0]
    return {62: "x86_64", 183: "aarch64", 40: "armv7l", 3: "i386"}.get(e_machine, f"elf_{e_machine}")


def is_binary_compatible(binary_path: Path) -> tuple[bool, str]:
    elf_arch = detect_elf_arch(binary_path)
    if elf_arch is None:
        return True, ""
    host = platform.machine().lower()
    if host in {"arm64", "aarch64"}:
        host = "aarch64"
    if host in {"amd64", "x86_64"}:
        host = "x86_64"
    if elf_arch != host:
        return False, f"Binary {binary_path.name} targets {elf_arch}, incompatible with host {host}"
    return True, ""


class MCPManager:
    def __init__(self, config, registry):
        self.config = config
        self.registry = registry
        self._sessions: list[tuple[str, AsyncExitStack]] = []
        self._specs: dict[str, dict[str, Any]] = {}
        self.loaded: list[dict[str, Any]] = []
        self.health: dict[str, dict[str, Any]] = {}

    async def load(self, config_path=None):
        config_path = Path(config_path) if config_path else (self.config.EXTENSION_ROOT / ".mcp.json")
        if not config_path.exists():
            return []
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"Error reading MCP config {config_path}: {e}")
            return []
        servers = data.get("mcpServers", data)
        for name, spec in servers.items():
            if isinstance(spec, dict) and spec.get("disabled"):
                self.health[name] = {"status": "disabled", "error": "", "checked_at": time.time()}
                continue
            self._specs[name] = spec
            try:
                await self._connect(name, spec)
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                self.health[name] = {"status": "unhealthy", "error": err, "checked_at": time.time()}
                print(f"MCP server '{name}' failed to connect: {err}")
        return self.loaded

    async def reconnect(self, name: str, retries: int = 2) -> dict[str, Any]:
        spec = self._specs.get(name)
        if spec is None:
            return {"ok": False, "error": f"Unknown MCP server '{name}'"}
        last_err = ""
        for attempt in range(retries + 1):
            try:
                await self._connect(name, spec)
                return {"ok": True, "server": name, "health": self.health.get(name)}
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < retries:
                    await asyncio.sleep(0.5 * (2 ** attempt))
        self.health[name] = {"status": "unhealthy", "error": last_err, "checked_at": time.time()}
        return {"ok": False, "server": name, "error": last_err}

    async def refresh_all(self) -> dict[str, Any]:
        results = {}
        for name in list(self._specs):
            results[name] = await self.reconnect(name, retries=1)
        return results

    async def _connect(self, name: str, spec: dict[str, Any]):
        from langchain_mcp_adapters.tools import load_mcp_tools
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.sse import sse_client
        from mcp.client.stdio import get_default_environment, stdio_client
        from mcp.client.streamable_http import streamablehttp_client

        keep = []
        for n, stack in self._sessions:
            if n != name:
                keep.append((n, stack))
                continue
            try:
                await stack.aclose()
            except BaseException:
                pass
        self._sessions = keep
        prev_names = [t for s in self.loaded if s.get("server") == name for t in s.get("tools", [])]
        for n in prev_names:
            try:
                self.registry.unregister(n)
            except Exception:
                pass
        self.loaded = [s for s in self.loaded if s.get("server") != name]

        timeout = float(spec.get("timeout", 20.0))
        stack = AsyncExitStack()
        url = spec.get("url")
        if url:
            transport = spec.get("transport", "http")
            if transport == "sse" or url.rstrip("/").endswith("/sse"):
                cm = sse_client(url)
                read, write = await asyncio.wait_for(stack.enter_async_context(cm), timeout=timeout)
            else:
                cm = streamablehttp_client(url)
                read, write, _ = await asyncio.wait_for(stack.enter_async_context(cm), timeout=timeout)
        else:
            root = self.config.EXTENSION_ROOT
            args = []
            for a in spec.get("args", []):
                p = Path(a)
                if not p.is_absolute() and not a.startswith("-"):
                    if (root / a).exists():
                        a = str(root / a)
                args.append(a)
            command = spec["command"]
            p = Path(command)
            if not p.is_absolute() and not shutil.which(command):
                cand = self.config.EXTENSION_ROOT / command
                if cand.exists():
                    command = str(cand)
            if command in ("python", "python3", "py"):
                command = sys.executable
            else:
                compat, reason = is_binary_compatible(Path(command))
                if not compat:
                    self.health[name] = {"status": "incompatible_arch", "error": reason, "checked_at": time.time()}
                    raise RuntimeError(reason)

            env = get_default_environment()
            for k, v in (spec.get("env") or {}).items():
                if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
                    v = os.environ.get(v[2:-1], v)
                env[k] = v
            params = StdioServerParameters(command=command, args=args, env=env)
            cm = stdio_client(params)
            read, write = await asyncio.wait_for(stack.enter_async_context(cm), timeout=timeout)

        try:
            session = await stack.enter_async_context(ClientSession(read, write))
            await asyncio.wait_for(session.initialize(), timeout=timeout)
            tools = await asyncio.wait_for(load_mcp_tools(session, server_name=name, tool_name_prefix=True), timeout=timeout)
        except BaseException:
            await stack.aclose()
            raise

        registered_names = []
        for t in tools:
            clean = re.sub(r"[^a-zA-Z0-9_]", "_", t.name)
            if self.registry.get(clean) is not None:
                clean = f"{re.sub(r'[^a-zA-Z0-9_]', '_', name)}_{clean}"
            t.name = clean
            meta = ToolMetadata(
                name=clean,
                description=t.description or f"MCP tool from {name}",
                category="mcp",
                timeout_seconds=int(timeout),
                source="mcp",
            )
            self.registry.register(t, metadata=meta, replace=True)
            registered_names.append(clean)

        self._sessions.append((name, stack))
        self.loaded.append({"name": name, "server": name, "tools": registered_names})
        self.health[name] = {
            "status": "healthy",
            "tool_count": len(registered_names),
            "error": "",
            "checked_at": time.time(),
        }

    async def close(self):
        for _name, stack in reversed(self._sessions):
            try:
                await stack.aclose()
            except Exception:
                pass
        self._sessions = []

    def tool_names(self):
        return [t for s in self.loaded for t in s["tools"]]
