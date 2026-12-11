"""LLM-created tool: list_skills"""
from __future__ import annotations
from pathlib import Path
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class Args(BaseModel):
    pass

def _skills_dir():
    return Path(__file__).resolve().parent.parent / "skills"

def run():
    d = _skills_dir()
    if not d.exists():
        return {"skills": []}
    out = []
    for sub in sorted(d.iterdir()):
        sk = sub / "SKILL.md"
        if sub.is_dir() and sk.exists():
            head = sk.read_text().split("\n", 1)
            out.append({"name": sub.name, "file": str(sk), "title": head[0] if head else ""})
    return {"skills": out}

tool = StructuredTool.from_function(func=run, name="list_skills", description="List skills available in the skills/ directory.", args_schema=Args)
