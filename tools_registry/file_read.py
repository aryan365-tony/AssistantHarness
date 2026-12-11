"""LLM-created tool: file_read"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    file_path: str = Field(description="Path to the file")

def run(file_path):
    """Read a file's exact contents from disk."""
    from pathlib import Path
    p = Path(file_path)
    try:
        return p.read_text()
    except Exception as e:
        return f"[read failed: {e}]"

tool = StructuredTool.from_function(
    func=run, name="file_read",
    description="Read a file's exact contents from disk.",
    args_schema=_Args,
)
