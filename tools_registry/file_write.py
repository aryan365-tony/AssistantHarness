"""LLM-created tool: file_write"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    file_path: str = Field(description="Destination path")
    content: str = Field(description="Exact content to write")

def run(file_path, content):
    """Write text content to a file (creates parent dirs)."""
    from pathlib import Path
    p = Path(file_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return f"wrote {len(content)} chars to {file_path}"

tool = StructuredTool.from_function(
    func=run, name="file_write",
    description="Write text content to a file (creates parent dirs).",
    args_schema=_Args,
)
