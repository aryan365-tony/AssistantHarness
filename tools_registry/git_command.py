"""LLM-created tool: git_command"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    repo_path: str = Field(description="Repo root")
    args: str = Field(description="Git arguments as a space-separated string")

def run(repo_path, args):
    """Run a git subcommand (e.g. 'status --short', 'log --oneline', 'diff', 'branch', 'commit -m "msg"', 'revert --no-edit HEAD') in a repo."""
    import subprocess, shlex
    from pathlib import Path
    repo = Path(repo_path)
    try:
        r = subprocess.run(["git"] + shlex.split(args), cwd=repo, capture_output=True, text=True)
        return f"exit={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    except FileNotFoundError:
        return "error: git not found"

tool = StructuredTool.from_function(
    func=run, name="git_command",
    description="Run a git subcommand (e.g. 'status --short', 'log --oneline', 'diff', 'branch', 'commit -m \"msg\"', 'revert --no-edit HEAD') in a repo.",
    args_schema=_Args,
)
