"""Shared runtime context and task-isolated execution contexts."""
from __future__ import annotations

import contextvars
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .contracts import CancellationToken, ToolResultEnvelope

CURRENT_TASK_CTX: contextvars.ContextVar["TaskExecutionContext | None"] = contextvars.ContextVar(
    "jarvis_current_task_ctx", default=None
)


def get_active_task_ctx() -> "TaskExecutionContext | None":
    return CURRENT_TASK_CTX.get()


@dataclass
class TaskExecutionContext:
    """Isolated per-task execution state preventing cross-task contamination."""
    task_id: str = ""
    objective_id: str = ""
    thread_id: str = ""
    working_dir: Path | None = None
    env_overrides: dict[str, str] = field(default_factory=dict)
    state_file: Path | None = None
    cancellation: CancellationToken = field(default_factory=CancellationToken)
    deadline: float | None = None
    memory_scope: str = "project"
    fencing_token: int = 0
    browser_context_id: str = ""
    tool_envelopes: list[ToolResultEnvelope] = field(default_factory=list)


class HarnessContext:
    def __init__(self, config: Config, llm, display, registry):
        self.config = config
        self.llm = llm
        self.display = display
        self.registry = registry
        self._sub_agent_fn = None
        self.interactive = False
        self.loaded_plugins = []
        self.mcp_loaded = []
        self.desktop = None
        self.desktop_client = None
        self.db = None
        self.memory = None
        self.telemetry = None
        self.terminal = None
        self.browser = None
        self.scheduler = None
        self.events = None
        self.resources = None
        self.remote = None
        self.daemon = None
        self.task_ctx: TaskExecutionContext | None = None

    @property
    def current_task_id(self) -> str:
        return self.task_ctx.task_id if self.task_ctx else ""

    @property
    def working_dir(self) -> Path:
        if self.task_ctx and self.task_ctx.working_dir is not None:
            return self.task_ctx.working_dir
        return Path(self.config.PROJECT_ROOT)

    @property
    def state_file(self) -> Path:
        if self.task_ctx and self.task_ctx.state_file is not None:
            return self.task_ctx.state_file
        return Path(self.config.STATE_FILE)

    def fork_for_task(
        self,
        *,
        task_id: str,
        objective_id: str = "",
        thread_id: str = "",
        working_dir: Path | str | None = None,
        env_overrides: dict[str, str] | None = None,
        cancellation: CancellationToken | None = None,
        deadline: float | None = None,
        memory_scope: str = "project",
        fencing_token: int = 0,
    ) -> "HarnessContext":
        """Create an isolated context for one concurrent task without mutating shared config."""
        forked_cfg = Config(self.config)
        root = Path(working_dir).resolve() if working_dir else Path(self.config.PROJECT_ROOT)
        forked_cfg["PROJECT_ROOT"] = root
        tid = thread_id or f"task-{task_id}"
        digest = hashlib.sha256(tid.encode()).hexdigest()
        state_file = Path(self.config.CHECKPOINT_DB).parent / "sessions" / digest / "todos.json"
        forked_cfg["STATE_FILE"] = state_file

        clone = HarnessContext(forked_cfg, self.llm, self.display, self.registry)
        clone.interactive = False
        clone.loaded_plugins = self.loaded_plugins
        clone.mcp_loaded = self.mcp_loaded
        clone.desktop = self.desktop
        clone.desktop_client = self.desktop_client
        clone.db = self.db
        clone.memory = self.memory
        clone.telemetry = self.telemetry
        clone.terminal = self.terminal
        clone.browser = self.browser
        clone.scheduler = self.scheduler
        clone.events = self.events
        clone.resources = self.resources
        clone.remote = self.remote
        clone.daemon = self.daemon
        clone.task_ctx = TaskExecutionContext(
            task_id=task_id,
            objective_id=objective_id,
            thread_id=tid,
            working_dir=root,
            env_overrides=dict(env_overrides or {}),
            state_file=state_file,
            cancellation=cancellation or CancellationToken(),
            deadline=deadline,
            memory_scope=memory_scope,
            fencing_token=fencing_token,
            browser_context_id=f"ctx-{task_id}",
        )
        if self._sub_agent_fn is not None:
            from .agents import run_sub_agent

            async def _isolated_sub_agent(role: str, sub_task: str) -> str:
                return await run_sub_agent(
                    role, sub_task, clone,
                    deadline=clone.task_ctx.deadline,
                    cancellation=clone.task_ctx.cancellation,
                )

            clone.set_sub_agent(_isolated_sub_agent)
        return clone

    async def close(self):
        try:
            if self.desktop is not None:
                self.desktop.close()
        finally:
            try:
                if self.desktop_client is not None:
                    self.desktop_client.close()
            except Exception:
                pass
            try:
                if self.browser is not None:
                    await self.browser.close()
            except Exception:
                pass
            try:
                if self.terminal is not None:
                    await self.terminal.close()
            except Exception:
                pass
            try:
                if self.db is not None:
                    self.db.close()
            except Exception:
                pass
            if hasattr(self.llm, "aclose"):
                await self.llm.aclose()
            elif hasattr(self.llm, "client"):
                await self.llm.client.close()

    def set_sub_agent(self, fn):
        self._sub_agent_fn = fn

    async def run_sub_agent(self, role: str, task: str) -> str:
        if self._sub_agent_fn is None:
            return "Error: sub-agent runner not configured."
        return await self._sub_agent_fn(role, task)
