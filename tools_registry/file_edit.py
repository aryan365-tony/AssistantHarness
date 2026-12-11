"""LLM-created tool: file_edit"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    file_path: str = Field(description="File to edit")
    old_string: str = Field(description="Exact unique string to replace")
    new_string: str = Field(description="Replacement text")

def run(file_path, old_string, new_string):
    """Replace a unique string in a file with new text."""
    from pathlib import Path
    p = Path(file_path)
    s = p.read_text()
    if old_string not in s:
        return "[edit failed: old_string not found]"
    if s.count(old_string) != 1:
        return f"[edit failed: old_string appears {s.count(old_string)} times]"
    p.write_text(s.replace(old_string, new_string, 1))
    return "edited"

tool = StructuredTool.from_function(
    func=run, name="file_edit",
    description="Replace a unique string in a file with new text.",
    args_schema=_Args,
)
