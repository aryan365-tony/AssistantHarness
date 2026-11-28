"""Plugin: `research` - auditable multi-round web research.

A plugin (not a create_tool file) because it needs ctx.llm and ctx.display; tools made with
create_tool get neither. The pipeline lives in harness/research.py.
"""
from __future__ import annotations
import asyncio
import re
import time
import uuid
from pathlib import Path
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

PLUGIN_INFO = {"name": "research_pro",
               "description": "Multi-round web research with quote-verified claims and an on-disk report"}


class ResearchArgs(BaseModel):
    question: str = Field(description="The research question, with any constraints (time range, region, what counts as evidence).")
    depth: int = Field(default=2, description="Search rounds, 1-3. Each round plans queries, fetches pages, extracts verified claims.")
    max_sources: int = Field(default=10, description="Maximum pages to fetch and read (default 10).")
    max_seconds: int = Field(default=600, description="Wall-clock limit for the whole run (default 600).")


def register(registry, ctx):
    from harness.research import run_research, summarize_for_model

    async def search(query: str, n: int):
        def run():
            try:
                from ddgs import DDGS                      # newer package name, if installed
            except ImportError:
                from duckduckgo_search import DDGS
            with DDGS() as d:
                return [{"title": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", "")}
                        for r in d.text(query, max_results=n)]
        return await asyncio.to_thread(run)             # DDGS is blocking; keep the event loop free

    async def fetch(url: str) -> str:
        from harness.tools.search import _fetch_url
        text = await _fetch_url(url, 30000)
        return "" if text.startswith(("Error fetching", "(no readable")) else text

    async def llm(system: str, user: str, max_tokens: int) -> str:
        resp = await ctx.llm.chat([{"role": "system", "content": system},
                                   {"role": "user", "content": user}], max_tokens=max_tokens)
        return resp.get("content", "")

    async def research(question: str, depth: int = 2, max_sources: int = 10, max_seconds: int = 600) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", question.lower())[:40].strip("-") or "research"
        out_dir = Path(ctx.config.CHECKPOINT_DB).parent / "research" / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}-{uuid.uuid4().hex[:12]}"
        result = await run_research(
            question, search=search, fetch=fetch, llm=llm, out_dir=out_dir,
            rounds=max(1, min(int(depth), 3)), max_sources=max(1, min(int(max_sources), 25)),
            max_seconds=max(60, min(int(max_seconds), 1800)), log=ctx.display.info)
        return summarize_for_model(result)

    registry.register(StructuredTool.from_function(
        coroutine=research, name="research", args_schema=ResearchArgs,
        description=("Run a multi-round web research job: plan queries, search, fetch pages in parallel, extract claims "
                     "that carry a quote verified against the page text, and write a cited report to disk. Returns the "
                     "report path, coverage numbers and the start of the report. Slow (minutes); use for questions that "
                     "need several sources, not for a single fact.")))
