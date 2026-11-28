"""Unrestricted terminal tool (runs arbitrary shell commands)."""
from __future__ import annotations
import subprocess, os
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class TerminalArgs(BaseModel):
    command: str = Field(description="The shell command to run (bash). No restrictions.")
    timeout: int = Field(default=600, description="Max seconds to wait (default 600).")

def make_terminal_tool(project_root, default_timeout: int = 600, max_output: int = 20000):
    def run_terminal(command: str, timeout: int = default_timeout) -> str:
        timeout = max(1, min(int(timeout), 3600))
        try:
            proc = subprocess.run(
                command, shell=True, capture_output=True, text=True,
                timeout=timeout, cwd=str(project_root),
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
            out = proc.stdout or ""
            err = proc.stderr or ""
            parts = []
            if out:
                parts.append(out)
            if err:
                parts.append(f"--- stderr ---\n{err}")
            result = "\n".join(parts) if parts else "(no output)"
            result += f"\n--- exit code: {proc.returncode} ---"
            if len(result) > max_output:
                half = max_output // 2
                result = result[:half] + f"\n\n... [truncated: {len(result)} chars] ...\n\n" + result[-half:]
            return result
        except subprocess.TimeoutExpired:
            return f"--- TIMEOUT after {timeout}s ---\nCommand was killed."
        except Exception as e:
            return f"--- ERROR ---\n{type(e).__name__}: {e}"

    return StructuredTool.from_function(
        func=run_terminal, name="terminal",
        description="Run an arbitrary shell command in the project directory and return stdout+stderr. No restrictions. Use this for builds, tests, git, installs, etc.",
        args_schema=TerminalArgs,
    )
