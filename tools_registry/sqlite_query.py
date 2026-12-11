"""LLM-created tool: sqlite_query"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import json, re, os, subprocess, datetime
from pathlib import Path
import httpx

class _Args(BaseModel):
    db_path: str = Field(description="")
    query: str = Field(description="")

def run(db_path, query):
    """Read-only SQLite query; rejects write operations."""
    import sqlite3
    # read-only: open with mode=ro
    if not re.match(r"^\s*(select|with|pragma|explain)", query, re.I):
        return json.dumps({"error": "read-only: only SELECT/WITH/EXPLAIN/PRAGMA allowed"})
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = conn.execute(query)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        result = {"columns": cols, "rows": rows}
    except Exception as e:
        result = {"error": str(e)}
    conn.close()
    return json.dumps(result, default=str)

tool = StructuredTool.from_function(
    func=run, name="sqlite_query",
    description="Read-only SQLite query; rejects write operations.",
    args_schema=_Args,
)
