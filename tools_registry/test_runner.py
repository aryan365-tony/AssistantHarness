"""LLM-created tool: test_runner"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    repo_path: str = Field(description="")
    target: str | None = Field(default=None, description="")
    timeout_sec: int | None = Field(default=None, description="")

def run(repo_path, target, timeout_sec):
    """Run pytest on a target path in a repo and return stdout/stderr/exit code."""
    import subprocess
    try:
        r = subprocess.run([".venv/bin/python", "-m", "pytest", target, "-q"], cwd=repo_path, capture_output=True, text=True, timeout=timeout_sec)
    except FileNotFoundError:
        r = subprocess.run(["python3", "-m", "pytest", target, "-q"], cwd=repo_path, capture_output=True, text=True, timeout=timeout_sec)
    except Exception as e:
        return f"error: {e}"
    return f"exit_code={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"

tool = StructuredTool.from_function(
    func=run, name="test_runner",
    description="Run pytest on a target path in a repo and return stdout/stderr/exit code.",
    args_schema=_Args,
)
