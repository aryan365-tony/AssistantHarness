"""LangGraph state definition."""
from __future__ import annotations
from typing import TypedDict, Any

class HarnessState(TypedDict, total=False):
    messages: list[dict]          # full conversation history
    task: str                     # original user task
    iteration: int                # agent loop iterations
    result: str                   # final answer
    done: bool                    # loop finished
    paused: bool
    window_start: int             # first message index kept in the model view (stable between compactions)
    notes: list[str]              # scratch notes for long-horizon memory
    error: str                    # last error message
