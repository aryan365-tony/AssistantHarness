"""LLM-created tool: rename_file"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    src: str = Field(description="")
    dst: str = Field(description="")

def run(src, dst):
    """Rename/move a file."""
    from pathlib import Path
    src, dst = Path(src), Path(dst)
    if not src.exists(): return f"error: {src} does not exist"
    src.rename(dst)
    return f"renamed {src} -> {dst}"

tool = StructuredTool.from_function(
    func=run, name="rename_file",
    description="Rename/move a file.",
    args_schema=_Args,
)
