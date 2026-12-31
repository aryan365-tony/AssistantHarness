"""Deep web search tools: web_search, fetch_url, deep_research."""
from __future__ import annotations
import re
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

class SearchArgs(BaseModel):
    query: str = Field(description="Search query.")
    max_results: int = Field(default=5, description="Number of results (default 5).")

class FetchArgs(BaseModel):
    url: str = Field(description="URL to fetch and extract readable text from.")
    max_chars: int = Field(default=12000, description="Max characters to return.")

class DeepResearchArgs(BaseModel):
    query: str = Field(description="Research question / topic.")
    max_sources: int = Field(default=6, description="Max sources to fetch.")

def _extract_text(html: str) -> str:
    try:
        import trafilatura
        text = trafilatura.extract(html, include_comments=False, include_tables=True)
        if text and len(text) > 100:
            return text
    except Exception:
        pass
    # fallback: strip tags
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        text = soup.get_text(separator="\n", strip=True)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text
    except Exception:
        return ""

async def _fetch_url(url: str, max_chars: int) -> str:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; HarnessBot/1.0)"}) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            html = resp.text
    except Exception as e:
        return f"Error fetching {url}: {e}"
    text = _extract_text(html)
    if not text:
        return f"(no readable text extracted from {url})"
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... [truncated: {len(text)} chars]"
    return text

def _get_ddgs():
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    return DDGS


def make_search_tools(ctx):
    """ctx: object with .llm (LLMClient), .display, .config."""
    max_output = ctx.config.get("max_tool_output_chars", 20000)

    async def web_search(query: str, max_results: int = 5) -> str:
        try:
            DDGS = _get_ddgs()
            results = []
            with DDGS() as ddgs:
                for r in ddgs.text(query, max_results=max_results):
                    results.append({"title": r.get("title", ""), "url": r.get("href", ""),
                                    "snippet": r.get("body", "")})
        except Exception as e:
            return f"Error searching: {e}"
        if not results:
            return "(no results found)"
        lines = []
        for i, r in enumerate(results, 1):
            lines.append(f"[{i}] {r['title']}\n    {r['url']}\n    {r['snippet']}")
        return "\n\n".join(lines)

    async def fetch_url(url: str, max_chars: int = 12000) -> str:
        return await _fetch_url(url, min(max_chars, max_output))

    async def deep_research(query: str, max_sources: int = 6) -> str:
        """Multi-hop research: search -> fetch -> synthesize -> follow-up search -> final report."""
        DDGS = _get_ddgs()
        import httpx
        # hop 1: search
        try:
            with DDGS() as ddgs:
                raw = list(ddgs.text(query, max_results=max_sources))
        except Exception as e:
            return f"Error searching: {e}"
        sources = []
        for r in raw:
            url = r.get("href", "")
            if not url:
                continue
            text = await _fetch_url(url, 6000)
            if text and not text.startswith("Error"):
                sources.append({"title": r.get("title", ""), "url": url, "text": text})
        if not sources:
            return "(no sources could be fetched)"
        # hop 2: LLM summarizes each source
        summaries = []
        for s in sources:
            try:
                resp = await ctx.llm.chat([
                    {"role": "system", "content": "Summarize the key facts and findings from this source in 3-6 bullet points. Be precise and cite specific details."},
                    {"role": "user", "content": f"Source: {s['title']}\nURL: {s['url']}\n\n{s['text'][:5000]}"},
                ], max_tokens=1500)
                summaries.append(f"### {s['title']}\nURL: {s['url']}\n{resp['content']}")
            except Exception as e:
                summaries.append(f"### {s['title']}\nURL: {s['url']}\n(summarization failed: {e})")
        # hop 3: follow-up search for gaps
        followups = []
        try:
            resp = await ctx.llm.chat([
                {"role": "system", "content": "Given the research query and the sources, propose 2-3 follow-up search queries to fill gaps. Return ONLY a JSON array of strings."},
                {"role": "user", "content": f"Query: {query}\n\nSources:\n" + "\n\n".join(summaries)[:8000]},
            ], max_tokens=500)
            import json
            txt = resp["content"].strip()
            txt = re.sub(r"^```(json)?", "", txt).strip().rstrip("`")
            try:
                followups = json.loads(txt)
            except Exception:
                followups = [l.strip("- ").strip('"').strip("'") for l in txt.splitlines() if l.strip()][:3]
        except Exception:
            followups = []
        extra = []
        for q in followups[:3]:
            try:
                with DDGS() as ddgs:
                    for r in ddgs.text(q, max_results=2):
                        url = r.get("href", "")
                        if url:
                            text = await _fetch_url(url, 4000)
                            if text and not text.startswith("Error"):
                                extra.append(f"Follow-up: {q}\nURL: {url}\n{text[:3000]}")
            except Exception:
                pass
        # hop 4: synthesize final report
        try:
            resp = await ctx.llm.chat([
                {"role": "system", "content": "You are a deep research assistant. Synthesize a comprehensive, well-structured report answering the query. Cite sources by URL. Use markdown."},
                {"role": "user", "content": f"Query: {query}\n\nSource summaries:\n" + "\n\n".join(summaries)[:12000] + "\n\nFollow-up findings:\n" + "\n\n".join(extra)[:8000]},
            ], max_tokens=4000)
            report = resp["content"]
        except Exception as e:
            report = f"(synthesis failed: {e})\n\n" + "\n\n".join(summaries)
        return f"# Deep Research: {query}\n\n{report}\n\n---\nSources:\n" + "\n".join(f"- {s['url']}" for s in sources)

    return [
        StructuredTool.from_function(coroutine=web_search, name="web_search",
            description="Search the web (DuckDuckGo) and return ranked results with snippets.",
            args_schema=SearchArgs),
        StructuredTool.from_function(coroutine=fetch_url, name="fetch_url",
            description="Fetch a URL and extract readable text content.",
            args_schema=FetchArgs),
        StructuredTool.from_function(coroutine=deep_research, name="deep_research",
            description="Deep multi-hop research: search -> fetch sources -> summarize -> follow-up searches -> synthesize a report.",
            args_schema=DeepResearchArgs),
    ]
