"""LLM-created tool: read_skill"""
from __future__ import annotations
from pathlib import Path
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class Args(BaseModel):
    name: str = Field(description="Skill name (directory under skills/)")

def run(name: str):
    p = Path(__file__).resolve().parent.parent / "skills" / name / "SKILL.md"
    if not p.exists():
        return {"error": f"skill not found: {name}"}
    return {"name": name, "content": p.read_text()}

tool = StructuredTool.from_function(func=run, name="read_skill", description="Read a skill's SKILL.md by name.", args_schema=Args)
