"""Build a bounded model view without modifying the checkpoint history."""
from __future__ import annotations
import json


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
# Stable sliding window + ledger.
#
# manage_context() above recomputes the cut point on every call, so once the
# history is over budget the front of the prompt changes every turn. That
# defeats server-side prefix caching and silently drops earlier results.
# plan_window() instead stores a cut point (window_start) and only advances it
# when the view exceeds `budget`, jumping down to `target * budget`. Between
# advances the prompt only grows at the end. build_ledger() lists what was
# cut so the model does not repeat it.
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
        start += 1                      # never begin inside a tool-call group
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
            continue                    # already counted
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
                entries.append(f"- {fn.get('name')}({_short(fn.get('arguments'), 110)}) -> "
                               f"{len(res)} chars; begins: {_short(first, 60)}")
        elif m.get("content"):
            entries.append(f"- earlier reply: {_short(m['content'], 160)}")
    from itertools import groupby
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
    head = ("Earlier steps were removed from your view to save space. Their results are NOT visible. "
            "Do not repeat them: if you need exact text again, re-run the call with a narrow range "
            "(read_file start_line/end_line, grep_files). Ledger, oldest first:")
    if dropped:
        head += f"\n(… {dropped} older entries not listed)"
    return head + "\n" + "\n".join(kept)
