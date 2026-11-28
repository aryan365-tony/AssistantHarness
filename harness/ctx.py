"""Shared harness context passed to tools, plugins, agents."""
from __future__ import annotations
from .config import Config

class HarnessContext:
    def __init__(self, config: Config, llm, display, registry):
        self.config = config
        self.llm = llm
        self.display = display
        self.registry = registry
        self._sub_agent_fn = None
        self.interactive = False
        self.loaded_plugins = []

    def set_sub_agent(self, fn):
        self._sub_agent_fn = fn

    async def run_sub_agent(self, role: str, task: str) -> str:
        if self._sub_agent_fn is None:
            return "Error: sub-agent runner not configured."
        return await self._sub_agent_fn(role, task)
