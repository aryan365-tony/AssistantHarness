"""Build a bounded, prefix-cache-friendly model view with compaction and output retrieval."""
from __future__ import annotations

import json
import math
import re
from itertools import groupby
from pathlib import Path
from typing import Any


def truncate_text(text: str, max_chars: int, label: str = "output") -> str:
    text = text or ""
    if len(text) <= max_chars:
        return text
    marker = f"\n[{label} truncated: {len(text)} chars total, middle removed]\n"
    if max_chars <= len(marker):
        return text[:max_chars]
    room = max_chars - len(marker)
    return text[:(room + 1) // 2] + marker + text[len(text) - room // 2:]


def total_chars(messages: list[dict]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


def estimate_tokens(value: str | list[dict] | dict) -> int:
    """Fast dependency-free token estimate (conservative ~3.5 chars/token + message framing)."""
    if isinstance(value, str):
        return max(1, math.ceil(len(value) / 3.5)) if value else 0
    if isinstance(value, dict):
        return 4 + estimate_tokens(json.dumps(value, ensure_ascii=False))
    return 3 + sum(estimate_tokens(m) for m in value)


def effective_char_budget(config: Any) -> int:
    """Compute effective char budget bounded by both context_budget_chars and context_window_tokens."""
    char_budget = int(config.get("context_budget_chars", 70000))
    tok_window = int(config.get("context_window_tokens", 0) or 0)
    max_tokens = int(config.get("max_tokens", 4096) or 4096)
    if tok_window > max_tokens:
        # Reserve space for output tokens + tool schemas (~25% safety margin)
        prompt_tokens = max(1024, int((tok_window - max_tokens) * 0.78))
        return min(char_budget, int(prompt_tokens * 3.5))
    return char_budget


def manage_context(messages: list[dict], budget: int, max_tool_output: int) -> list[dict]:
    """Pin instructions and the active request. Keep recent tool exchanges intact."""
    latest_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)

    def bounded(i):
        msg = messages[i]
        if msg["role"] == "tool":
            return dict(msg, content=truncate_text(msg.get("content"), max_tool_output, "tool output"))
        return msg

    selected = {i: m for i, m in enumerate(messages) if m["role"] == "system" or i == latest_user}
    used = total_chars(list(selected.values()))
    end = len(messages)
    while end:
        start = end - 1
        if start in selected:
            end = start
            continue
        while start > 0 and messages[start]["role"] == "tool" and start - 1 not in selected:
            start -= 1
        group = [bounded(i) for i in range(start, end)]
        cost = total_chars(group)
        if used + cost > budget and end != len(messages):
            break
        selected.update(zip(range(start, end), group))
        used += cost
        end = start
    return [selected[i] for i in sorted(selected)]


# ---------------------------------------------------------------------------
# Stable sliding window + ledger + hierarchical working notes.
# ---------------------------------------------------------------------------
def _bounded(msg: dict, max_tool_output: int) -> dict:
    if msg["role"] == "tool":
        return dict(msg, content=truncate_text(msg.get("content"), max_tool_output, "tool output"))
    return msg


def _pinned(messages: list[dict]) -> set[int]:
    latest_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    return {i for i, m in enumerate(messages) if m["role"] == "system" or i == latest_user}


def _group_starts(messages: list[dict]) -> list[int]:
    """Start index of each atomic group: an assistant tool call plus its tool results."""
    return [i for i, m in enumerate(messages) if m["role"] != "tool"]


def window_indices(messages: list[dict], start: int) -> list[int]:
    return sorted(_pinned(messages) | set(range(max(0, start), len(messages))))


def plan_window(messages: list[dict], start: int, budget: int, max_tool_output: int,
                target: float = 0.5) -> int:
    """Return the (never smaller) window start. Advances only when the view is over budget."""
    n = len(messages)
    start = min(max(start or 0, 0), n)
    while start < n and messages[start]["role"] == "tool":
        start += 1  # never begin inside a tool-call group

    def cost(idx):
        return total_chars([_bounded(messages[i], max_tool_output) for i in idx])

    if cost(window_indices(messages, start)) <= budget:
        return start
    pinned = _pinned(messages)
    used = cost(sorted(pinned))
    starts = _group_starts(messages)
    new_start = n
    for k in range(len(starts) - 1, -1, -1):
        s = starts[k]
        e = starts[k + 1] if k + 1 < len(starts) else n
        if s in pinned and e - s == 1:
            continue
        c = cost(range(s, e))
        if used + c > budget * target and new_start != n:
            break
        new_start = s
        used += c
    return max(new_start, start)


def windowed_view(messages: list[dict], start: int, max_tool_output: int) -> list[dict]:
    return [_bounded(messages[i], max_tool_output) for i in window_indices(messages, start)]


def _short(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def build_ledger(messages: list[dict], start: int, max_chars: int = 3500) -> str:
    """One line per call or message that fell out of the window (since the first omitted message)."""
    if start <= 0:
        return ""
    pinned = _pinned(messages)
    results = {m.get("tool_call_id"): m.get("content") or "" for m in messages if m["role"] == "tool"}
    entries: list[str] = []
    for i in range(start):
        m = messages[i]
        if i in pinned or m["role"] == "tool":
            continue
        if m["role"] == "user":
            entries.append(f"- earlier user request: {_short(m.get('content'), 160)}")
        elif m.get("tool_calls"):
            if m.get("content"):
                entries.append(f"- you said: {_short(m['content'], 100)}")
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                res = results.get(tc.get("id"), "")
                first = res.strip().splitlines()[0] if res.strip() else ""
                entries.append(
                    f"- {fn.get('name')}({_short(fn.get('arguments'), 110)}) -> "
                    f"{len(res)} chars; begins: {_short(first, 60)}"
                )
        elif m.get("content"):
            entries.append(f"- earlier reply: {_short(m['content'], 160)}")
    merged = []
    for line, group in groupby(entries):
        count = sum(1 for _ in group)
        merged.append(line if count == 1 else f"{line}  (x{count})")
    kept, size = [], 0
    for line in reversed(merged):
        if size + len(line) + 1 > max_chars and kept:
            break
        kept.append(line)
        size += len(line) + 1
    kept.reverse()
    dropped = len(merged) - len(kept)
    head = (
        "Earlier steps were removed from your view to save space. Their results are NOT visible. "
        "Do not repeat them: if you need exact text again, re-run the call with a narrow range "
        "(read_file start_line/end_line, grep_files). Ledger, oldest first:"
    )
    if dropped:
        head += f"\n(… {dropped} older entries not listed)"
    return head + "\n" + "\n".join(kept)


def compact_dropped_history(
    messages: list[dict],
    old_start: int,
    new_start: int,
    existing_notes: list[str] | None = None,
    max_notes: int = 16,
    max_total_chars: int = 2400,
) -> list[str]:
    """Extract durable facts (edits, commands, failures, constraints) from newly compacted turns."""
    notes = list(existing_notes or [])
    if new_start <= old_start:
        return notes
    results = {m.get("tool_call_id"): m.get("content") or "" for m in messages if m.get("role") == "tool"}
    new_items: list[str] = []
    for m in messages[old_start:new_start]:
        role = m.get("role")
        if role == "user":
            txt = _short(m.get("content"), 180)
            if txt:
                new_items.append(f"Constraint/User: {txt}")
        elif role == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                res = results.get(tc.get("id"), "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                if name in {"write_file", "edit_file", "file_write", "file_edit"}:
                    path = args.get("path", "?")
                    status = "FAILED" if res.startswith("Error") else "updated"
                    new_items.append(f"File {status}: {path}")
                elif name in {"terminal", "terminal_run"}:
                    cmd = _short(args.get("command", ""), 90)
                    exit_m = re.search(r"exit code:\s*(-?\d+)", res)
                    code = exit_m.group(1) if exit_m else "?"
                    new_items.append(f"Command `{cmd}` -> exit={code}")
                elif res.startswith(("Error", "--- ERROR", "--- TIMEOUT")):
                    new_items.append(f"Failure in {name}: {_short(res, 140)}")
                elif name == "manage_todo" and args.get("action") in {"add", "done", "update"}:
                    new_items.append(f"Todo {args.get('action')}: {_short(res, 120)}")
    # Deduplicate preserving order and bound memory to prevent recursive context growth
    seen = set(notes)
    for item in new_items:
        if item not in seen:
            notes.append(item)
            seen.add(item)
    while len(notes) > max_notes or sum(len(n) + 2 for n in notes) > max_total_chars:
        if len(notes) <= 1:
            if notes:
                notes[0] = _short(notes[0], max_total_chars)
            break
        notes.pop(0)
    return notes


def retrieve_spilled_section(path: str | Path, query: str, max_chars: int = 3000) -> str:
    """Retrieve matching lines + surrounding context from a spilled output file."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return f"Error: spilled output not found: {path}"
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    if not query.strip():
        return "\n".join(lines[:80])[:max_chars]
    terms = [t.lower() for t in re.findall(r"[a-zA-Z0-9_.-]{2,}", query)]
    hits: list[int] = []
    for idx, line in enumerate(lines):
        low = line.lower()
        if any(t in low for t in terms):
            hits.append(idx)
    if not hits:
        return f"(no matches for {query!r} in {p.name}; total {len(lines)} lines)"
    selected: list[str] = []
    used = 0
    seen_lines: set[int] = set()
    for idx in hits:
        for j in range(max(0, idx - 2), min(len(lines), idx + 3)):
            if j in seen_lines:
                continue
            seen_lines.add(j)
            entry = f"{j + 1}: {lines[j]}"
            if used + len(entry) + 1 > max_chars:
                return "\n".join(selected) + f"\n... [truncated; {len(hits)} matching lines in {p.name}]"
            selected.append(entry)
            used += len(entry) + 1
    return "\n".join(selected)


def load_project_instructions(project_root: Path | str, max_chars: int = 2400) -> str:
    """Load repository-level assistant instructions if present."""
    root = Path(project_root)
    for rel in ("AGENTS.md", "JARVIS.md", ".harness/instructions.md"):
        p = root / rel
        if p.exists() and p.is_file():
            try:
                text = p.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return f"Project instructions ({rel}):\n" + truncate_text(text, max_chars, rel)
            except OSError:
                pass
    return ""
