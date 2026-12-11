"""Filesystem tools: read, write, edit (with diff + safe fallback), list, glob, grep, output retrieval."""
from __future__ import annotations

import difflib
import os
import re
from pathlib import Path

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from ..context import retrieve_spilled_section
from ..ctx import get_active_task_ctx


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


class RetrieveOutputArgs(BaseModel):
    path: str = Field(description="Path to spilled tool output file.")
    query: str = Field(default="", description="Keywords to retrieve matching sections.")
    max_chars: int = Field(default=3000, ge=200, le=12000)


def _resolve(project_root, path):
    tctx = get_active_task_ctx()
    base = tctx.working_dir if (tctx and tctx.working_dir is not None) else Path(project_root)
    p = Path(path)
    if not p.is_absolute():
        p = base / p
    return p


def _unique_trimmed_match(text: str, old_string: str) -> tuple[int, int] | None:
    """If exact match fails, match lines with trailing whitespace stripped when unambiguous."""
    old_lines = [l.rstrip() for l in old_string.splitlines()]
    if not old_lines:
        return None
    src_lines = text.splitlines(keepends=True)
    src_norm = [l.rstrip("\r\n").rstrip() for l in src_lines]
    n = len(old_lines)
    matches = []
    for i in range(0, len(src_norm) - n + 1):
        if src_norm[i:i + n] == old_lines:
            start_off = sum(len(x) for x in src_lines[:i])
            end_off = sum(len(x) for x in src_lines[:i + n])
            # preserve trailing newline if old_string didn't include one
            if not old_string.endswith(("\n", "\r")) and src_lines[i + n - 1].endswith("\n"):
                end_off -= 1
            matches.append((start_off, end_off))
    return matches[0] if len(matches) == 1 else None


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
        reserve = min(160, max_output // 4)
        room = max_output - reserve
        shown, used = [], 0
        for number, line in enumerate(selected, first):
            text = f"{number}: {line}"
            if used + len(text) + 1 > room and shown:
                break
            if len(text) > room:
                text = text[:room] + " …[line truncated]"
            shown.append(text)
            used += len(text) + 1
        out = "\n".join(shown)
        if len(shown) < len(selected):
            last = first + len(shown) - 1
            out += (
                f"\n... [showing lines {first}-{last} of {total}; "
                f"call read_file with start_line={last + 1} to continue]"
            )
        return out

    def write_file(path: str, content: str) -> str:
        p = _resolve(project_root, path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            return f"Wrote {len(content)} chars to {path}"
        except Exception as e:
            return f"Error writing {path}: {e}"

    def edit_file(path: str, old_string: str, new_string: str) -> str:
        p = _resolve(project_root, path)
        if not p.exists():
            return f"Error: file not found: {path}"
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            return f"Error reading {path}: {e}"
        count = text.count(old_string)
        if count == 1:
            updated = text.replace(old_string, new_string, 1)
        elif count > 1:
            return f"Error: old_string appears {count} times in {path}; must be unique"
        else:
            span = _unique_trimmed_match(text, old_string)
            if span is None:
                return f"Error: old_string not found in {path}"
            updated = text[:span[0]] + new_string + text[span[1]:]

        p.write_text(updated, encoding="utf-8")
        diff_lines = list(difflib.unified_diff(
            text.splitlines(), updated.splitlines(),
            fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="", n=2,
        ))
        diff_preview = "\n".join(diff_lines[:30])
        suffix = f"\n{diff_preview}" if diff_preview else ""
        return f"Edited {path}: replaced 1 occurrence ({len(old_string)} -> {len(new_string)} chars){suffix}"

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

    def retrieve_output(path: str, query: str = "", max_chars: int = 3000) -> str:
        return retrieve_spilled_section(_resolve(project_root, path), query, max_chars=max_chars)

    return [
        StructuredTool.from_function(func=read_file, name="read_file",
            description="Read a file (optionally a line range) with line numbers.",
            args_schema=ReadArgs),
        StructuredTool.from_function(func=write_file, name="write_file",
            description="Write a file with full content (creates parent dirs).",
            args_schema=WriteArgs),
        StructuredTool.from_function(func=edit_file, name="edit_file",
            description="Edit a file by replacing a unique exact string (returns unified diff).",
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
        StructuredTool.from_function(func=retrieve_output, name="retrieve_output",
            description="Retrieve matching sections from a saved large tool output file.",
            args_schema=RetrieveOutputArgs),
    ]
