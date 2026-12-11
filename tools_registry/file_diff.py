"""LLM-created tool: file_diff"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    path_a: str = Field(description="")
    path_b: str = Field(description="")

def run(path_a, path_b):
    """Compare two files and return a unified diff."""
    import difflib
    from pathlib import Path
    old = Path(path_a).read_text().splitlines()
    new = Path(path_b).read_text().splitlines()
    diff = difflib.unified_diff(old, new, fromfile=path_a, tofile=path_b, lineterm='')
    out = "\n".join(diff)
    return out if out.strip() else "(no differences)"

tool = StructuredTool.from_function(
    func=run, name="file_diff",
    description="Compare two files and return a unified diff.",
    args_schema=_Args,
)
