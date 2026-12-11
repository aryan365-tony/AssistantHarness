"""LLM-created tool: repo_search"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    repo_path: str = Field(description="Path to repo root")
    pattern: str = Field(description="Regex pattern")

def run(repo_path, pattern):
    """Search file contents in a repo for a regex pattern. Returns file:line: line matches."""
    import subprocess, re, json
    from pathlib import Path
    root = Path(repo_path).resolve()
    matches = []
    for p in root.rglob('*'):
        if p.is_file() and not any(part.startswith('.') or part == '.venv' or part == 'node_modules' for part in p.relative_to(root).parts):
            try:
                txt = p.read_text(errors='ignore')
            except Exception:
                continue
            for i, line in enumerate(txt.splitlines(), 1):
                if re.search(pattern, line):
                    matches.append(f"{p.relative_to(root)}:{i}: {line.strip()}")
                    if len(matches) >= 50:
                        return "\n".join(matches) + "\n(truncated)"
    return "\n".join(matches) if matches else "(no matches)"

tool = StructuredTool.from_function(
    func=run, name="repo_search",
    description="Search file contents in a repo for a regex pattern. Returns file:line: line matches.",
    args_schema=_Args,
)
