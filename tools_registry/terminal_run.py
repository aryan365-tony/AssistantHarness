"""LLM-created tool: terminal_run"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    command: str = Field(description="")
    timeout_sec: int | None = Field(default=None, description="")

def run(command, timeout_sec):
    """Run a shell command with stdout/stderr/exit code and timeout."""
    import subprocess
    try:
        r = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout_sec)
        status = "ok"
    except subprocess.TimeoutExpired as e:
        status = "timeout"
        r = type("R", (), {"stdout": e.stdout or "", "stderr": (e.stderr or "") + "\n[timeout]", "returncode": -1})()
        if isinstance(r.stdout, bytes): r.stdout = r.stdout.decode(errors="replace")
        if isinstance(r.stderr, bytes): r.stderr = r.stderr.decode(errors="replace")
    except Exception as e:
        return f"error: {e}"
    return f"status={status}\nexit_code={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"

tool = StructuredTool.from_function(
    func=run, name="terminal_run",
    description="Run a shell command with stdout/stderr/exit code and timeout.",
    args_schema=_Args,
)
