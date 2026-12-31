"""LangGraph state definition."""
from __future__ import annotations

from typing import Any, TypedDict


class HarnessState(TypedDict, total=False):
    messages: list[dict]              # full conversation history
    task: str                         # original user task
    iteration: int                    # agent loop iterations
    result: str                       # final answer
    done: bool                        # loop finished
    paused: bool
    cancelled: bool
    window_start: int                 # first message index kept in the model view
    notes: list[str]                  # compacted working memory notes
    error: str                        # last error message
    objective_id: str                 # persistent objective ID
    objective_status: str             # ObjectiveStatus value
    plan: list[dict[str, Any]]        # serialized ExecutablePlan steps
    criteria: list[dict[str, Any]]    # explicit SuccessCriterion dicts
    route: str                        # adaptive execution mode
    recalled_memory: str              # cached memory block kept stable across turns for KV prefix cache
    tool_envelopes: list[dict[str, Any]]  # serialized ToolResultEnvelope records
    verification: dict[str, Any]      # latest authoritative verification report
