"""LLM-created tool: ast_symbols"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    file_path: str = Field(description="Path to a Python file")

def run(file_path):
    """Python AST symbol lookup: list functions, classes, and top-level assignments in a file."""
    import ast
    from pathlib import Path
    src = Path(file_path).read_text()
    tree = ast.parse(src)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
            out.append(f"{type(node).__name__} {node.name} (line {node.lineno})")
        elif isinstance(node, ast.Assign):
            try:
                name = node.targets[0].id
                out.append(f"Assign {name} (line {node.lineno})")
            except AttributeError:
                pass
    return "\n".join(out) if out else "(no symbols found)"

tool = StructuredTool.from_function(
    func=run, name="ast_symbols",
    description="Python AST symbol lookup: list functions, classes, and top-level assignments in a file.",
    args_schema=_Args,
)
