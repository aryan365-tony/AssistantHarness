"""Filesystem tools: read, write, edit, list, glob, grep."""
from __future__ import annotations
import os, re
from pathlib import Path
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class ReadArgs(BaseModel):
    path: str = Field(description="Relative or absolute path to the file.")
    start_line: int | None = Field(default=None, description="1-indexed start line (optional).")
    end_line: int | None = Field(default=None, description="1-indexed end line, inclusive (optional).")

class WriteArgs(BaseModel):
    path: str = Field(description="Relative or absolute path to the file to write.")
    content: str = Field(description="Full content to write.")

class EditArgs(BaseModel):
    path: str = Field(description="Path to the file to edit.")
    old_string: str = Field(description="Exact text to replace (must appear exactly once).")
    new_string: str = Field(description="Replacement text.")

class ListArgs(BaseModel):
    path: str = Field(default=".", description="Directory to list (default: project root).")

class GlobArgs(BaseModel):
    pattern: str = Field(description="Glob pattern, e.g. '**/*.py'.")
    path: str = Field(default=".", description="Directory to search in.")

class GrepArgs(BaseModel):
    pattern: str = Field(description="Regex pattern to search for.")
    path: str = Field(default=".", description="File or directory to search in.")
    max_results: int = Field(default=50, description="Max matches to return.")

def _resolve(project_root, path):
    p = Path(path)
    if not p.is_absolute():
        p = project_root / p
    return p

def make_filesystem_tools(project_root, max_output: int = 20000):
    def read_file(path: str, start_line=None, end_line=None) -> str:
        p = _resolve(project_root, path)
        if not p.exists():
            return f"Error: file not found: {path}"
        if not p.is_file():
            return f"Error: not a file: {path}"
        try:
            lines = p.read_text(errors="replace").splitlines()
        except Exception as e:
            return f"Error reading {path}: {e}"
        first = max(1, int(start_line or 1))
        total = len(lines)
        selected = lines[first - 1:end_line]
        reserve = min(160, max_output // 4)          # room for the continuation footer
        room = max_output - reserve
        shown, used = [], 0
        for number, line in enumerate(selected, first):
            text = f"{number}: {line}"
            if used + len(text) + 1 > room and shown:
                break
            if len(text) > room:                       # one enormous line: cut it, say so
                text = text[:room] + " …[line truncated]"
            shown.append(text)
            used += len(text) + 1
        out = "\n".join(shown)
        if len(shown) < len(selected):
            last = first + len(shown) - 1
            out += (f"\n... [showing lines {first}-{last} of {total}; "
                    f"call read_file with start_line={last + 1} to continue]")
        return out

    def write_file(path: str, content: str) -> str:
        p = _resolve(project_root, path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            return f"Wrote {len(content)} chars to {path}"
        except Exception as e:
            return f"Error writing {path}: {e}"

    def edit_file(path: str, old_string: str, new_string: str) -> str:
        p = _resolve(project_root, path)
        if not p.exists():
            return f"Error: file not found: {path}"
        try:
            text = p.read_text()
        except Exception as e:
            return f"Error reading {path}: {e}"
        count = text.count(old_string)
        if count == 0:
            return f"Error: old_string not found in {path}"
        if count > 1:
            return f"Error: old_string appears {count} times in {path}; must be unique"
        p.write_text(text.replace(old_string, new_string, 1))
        return f"Edited {path}: replaced 1 occurrence ({len(old_string)} -> {len(new_string)} chars)"

    def list_dir(path: str = ".") -> str:
        p = _resolve(project_root, path)
        if not p.exists():
            return f"Error: not found: {path}"
        if p.is_file():
            return f"{path} is a file"
        try:
            entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            lines = []
            for e in entries:
                try:
                    size = e.stat().st_size if e.is_file() else ""
                    suffix = f" ({size} B)" if e.is_file() else "/"
                    lines.append(f"{e.name}{suffix}")
                except Exception:
                    lines.append(e.name)
            out = "\n".join(lines)
            if len(out) > max_output:
                out = out[:max_output] + "\n... [truncated]"
            return out if out else "(empty directory)"
        except Exception as e:
            return f"Error listing {path}: {e}"

    def glob_files(pattern: str, path: str = ".") -> str:
        p = _resolve(project_root, path)
        try:
            matches = sorted(p.glob(pattern))
            lines = [str(m.relative_to(project_root)) if m.is_absolute() else str(m) for m in matches[:200]]
            return "\n".join(lines) if lines else "(no matches)"
        except Exception as e:
            return f"Error: {e}"

    def grep_files(pattern: str, path: str = ".", max_results: int = 50) -> str:
        p = _resolve(project_root, path)
        try:
            rx = re.compile(pattern)
        except Exception as e:
            return f"Error: invalid regex: {e}"
        def project_files():
            if p.is_file():
                yield p
                return
            # Avoid searching checkpoint history, VCS objects and installed packages.
            excluded = {".harness", ".git", ".venv", "__pycache__", "node_modules"}
            for directory, dirs, names in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in excluded)
                for name in sorted(names):
                    yield Path(directory) / name

        results = []
        for f in project_files():
            if not f.is_file():
                continue
            try:
                if f.stat().st_size > 2_000_000:
                    continue
                text = f.read_text(errors="replace")
            except Exception:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    try:
                        rel = str(f.relative_to(project_root))
                    except Exception:
                        rel = str(f)
                    results.append(f"{rel}:{i}: {line.strip()[:200]}")
                    if len(results) >= max_results:
                        return "\n".join(results) + f"\n... [{len(results)} results, capped at {max_results}]"
        return "\n".join(results) if results else "(no matches)"

    return [
        StructuredTool.from_function(func=read_file, name="read_file",
            description="Read a file (optionally a line range) with line numbers.",
            args_schema=ReadArgs),
        StructuredTool.from_function(func=write_file, name="write_file",
            description="Write a file with full content (creates parent dirs).",
            args_schema=WriteArgs),
        StructuredTool.from_function(func=edit_file, name="edit_file",
            description="Edit a file by replacing a unique exact string.",
            args_schema=EditArgs),
        StructuredTool.from_function(func=list_dir, name="list_dir",
            description="List a directory's contents.",
            args_schema=ListArgs),
        StructuredTool.from_function(func=glob_files, name="glob_files",
            description="Find files matching a glob pattern.",
            args_schema=GlobArgs),
        StructuredTool.from_function(func=grep_files, name="grep_files",
            description="Search file contents with a regex.",
            args_schema=GrepArgs),
    ]
