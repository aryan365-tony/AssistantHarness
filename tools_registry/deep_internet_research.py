"""LLM-created tool: deep_internet_research  (v2: multi-source backends)"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import httpx
import re
import urllib.parse
import json

class _Args(BaseModel):
    query: str = Field(description="Research question or topic.")
    max_sources: int | None = Field(default=None, description="Max sources to fetch and include (default 10).")
    sources: str | None = Field(default=None, description="One of all|general|news|repos|forums (default all)")

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

def _fetch_text(url, max_chars=6000):
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get(url)
            r.raise_for_status()
            html = r.text
        try:
            import trafilatura
            txt = trafilatura.extract(html, include_comments=False, include_tables=True)
            if txt and len(txt) > 200:
                return txt[:max_chars]
        except Exception:
            pass
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "lxml")
            for t in soup(["script", "style", "nav", "footer", "header", "aside"]): t.decompose()
            return soup.get_text("\n", strip=True)[:max_chars]
        except Exception:
            text = re.sub(r"<[^>]+>", " ", html)
            return re.sub(r"\s+", " ", text)[:max_chars]
    except Exception as e:
        return f"[fetch failed: {e}]"

def _cat(u):
    u = u.lower()
    if "github.com" in u or "gitlab.com" in u or "bitbucket.org" in u: return "repo"
    if any(x in u for x in ["reddit.com", "stackoverflow.com", "stackexchange", "forum", "discourse",
                            "news.ycombinator.com", "hackernews", "dev.to", "medium.com", "lemmy", "mastodon"]): return "forum"
    if any(x in u for x in ["arxiv.org", "semanticscholar.org", "openalex.org", "doi.org", "ncbi.nlm.nih.gov", "scholar.google"]): return "research"
    if any(x in u for x in ["news", "bbc", "reuters", "apnews", "npr", "cnn", "theguardian", "nytimes",
                            "wsj", "bloomberg", "aljazeera", "politico"]): return "news"
    if "wikipedia.org" in u or "wiktionary" in u: return "reference"
    return "web"

# ---------- search backends ----------
def _ddgs_text(query, max_results=6):
    out = []
    try:
        from duckduckgo_search import DDGS
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=max_results):
                u = r.get("href") or r.get("url")
                if u: out.append({"title": r.get("title", ""), "url": u, "snippet": (r.get("body") or "")[:400], "backend": "ddgs"})
            try:
                for r in ddgs.news(query, max_results=5):
                    u = r.get("url")
                    if u: out.append({"title": r.get("title", ""), "url": u, "snippet": (r.get("body") or "")[:400], "backend": "ddgs-news", "source_name": r.get("source", "")})
            except Exception:
                pass
    except Exception as e:
        out.append({"title": "[ddgs error]", "url": "", "snippet": str(e)[:200], "backend": "ddgs"})
    return out

def _bing(query, max_results=8):
    url = "https://www.bing.com/search?q=" + urllib.parse.quote(query) + "&count=" + str(max_results)
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get(url)
            r.raise_for_status()
            # Bing embeds results in HTML; parse anchors with href and <h2>
            for m in re.finditer(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
                href, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
                if href.startswith("http") and "bing.com" not in href:
                    out.append({"title": title, "url": href, "snippet": "", "backend": "bing"})
                if len(out) >= max_results: break
    except Exception as e:
        out.append({"title": "[bing error]", "url": "", "snippet": str(e)[:200], "backend": "bing"})
    return out

def _searx(query, max_results=8):
    endpoints = [
        "https://searx.be/search?q={q}&format=json",
        "https://searx.org/search?q={q}&format=json",
        "https://search.inetol.com/search?q={q}&format=json",
    ]
    out = []
    for ep in endpoints:
        try:
            with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
                r = c.get(ep.format(q=urllib.parse.quote(query)))
                if r.status_code != 200: continue
                data = r.json()
                for item in data.get("results", [])[:max_results]:
                    u = item.get("url")
                    if u: out.append({"title": item.get("title", ""), "url": u, "snippet": (item.get("content") or "")[:400], "backend": "searxng"})
                if out: break
        except Exception:
            continue
    if not out:
        out.append({"title": "[searx error]", "url": "", "snippet": "all public instances blocked/unreachable", "backend": "searxng"})
    return out

def _wikipedia(query, max_results=5):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get("https://en.wikipedia.org/w/api.php", params={
                "action": "query", "list": "search", "srsearch": query,
                "srlimit": max_results, "format": "json"})
            data = r.json()
            for item in data.get("query", {}).get("search", []):
                title = item.get("title")
                url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
                snippet = re.sub(r"<[^>]+>", "", item.get("snippet", ""))
                out.append({"title": title, "url": url, "snippet": snippet[:400], "backend": "wikipedia"})
    except Exception as e:
        out.append({"title": "[wikipedia error]", "url": "", "snippet": str(e)[:200], "backend": "wikipedia"})
    return out

def _github(query, max_results=6):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers={**UA, "Accept": "application/vnd.github+json"}) as c:
            r = c.get("https://api.github.com/search/repositories", params={"q": query, "per_page": max_results})
            if r.status_code == 200:
                for item in r.json().get("items", []):
                    out.append({"title": item.get("full_name", ""), "url": item.get("html_url"),
                                "snippet": (item.get("description") or "")[:400], "backend": "github"})
            else:
                out.append({"title": "[github error]", "url": "", "snippet": f"status {r.status_code}", "backend": "github"})
    except Exception as e:
        out.append({"title": "[github error]", "url": "", "snippet": str(e)[:200], "backend": "github"})
    return out

def _reddit(query, max_results=6):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get("https://www.reddit.com/search.json", params={"q": query, "limit": max_results, "sort": "relevance"})
            if r.status_code == 200:
                for post in r.json().get("data", {}).get("children", []):
                    d = post.get("data", {})
                    url = "https://www.reddit.com" + d.get("permalink", "") if d.get("permalink") else ""
                    if url:
                        out.append({"title": d.get("title", ""), "url": url,
                                    "snippet": (d.get("selftext") or "")[:400], "backend": "reddit"})
            else:
                out.append({"title": "[reddit error]", "url": "", "snippet": f"status {r.status_code}", "backend": "reddit"})
    except Exception as e:
        out.append({"title": "[reddit error]", "url": "", "snippet": str(e)[:200], "backend": "reddit"})
    return out

def run(query, max_sources=10, sources="all"):
    """Research across multiple backends: DuckDuckGo, Bing, SearXNG, Wikipedia, GitHub, Reddit, arXiv, HackerNews, Stack Exchange, OpenAlex, Semantic Scholar."""
    from datetime import datetime
    max_sources = max_sources or 10
    sources_filter = (sources or "all").lower()
    variants = [query, query + " news", query + " github", query + " forum discussion", query + " latest"]
    backends = []
    if sources_filter in ("all", "general", "news"):
        backends += [("ddgs", lambda q: _ddgs_text(q, 6)), ("bing", lambda q: _bing(q, 8)), ("searx", lambda q: _searx(q, 8))]
    if sources_filter in ("all", "general"):
        backends += [("wikipedia", lambda q: _wikipedia(q, 5))]
    if sources_filter in ("all", "repos", "general"):
        backends.append(("github", lambda q: _github(q, 6)))
    if sources_filter in ("all", "forums"):
        backends += [("reddit", lambda q: _reddit(q, 6)), ("hackernews", lambda q: _hackernews(q, 5)), ("stackexchange", lambda q: _stackexchange(q, 5))]
    if sources_filter in ("all", "general"):
        backends += [("arxiv", lambda q: _arxiv(q, 5)), ("openalex", lambda q: _openalex(q, 5)), ("semanticscholar", lambda q: _semantic_scholar(q, 5))]
    seen = {}; results = []
    for name, fn in backends:
        try:
            for r in fn(query):
                u = r.get("url")
                if not u or u in seen: continue
                seen[u] = True
                results.append(r)
        except Exception as e:
            results.append({"title": f"[{name} error]", "url": "", "snippet": str(e)[:200], "backend": name})
    # extra ddgs variant fan-out for general mode
    if sources_filter in ("all", "general", "news"):
        try:
            from duckduckgo_search import DDGS
            with DDGS() as ddgs:
                for v in [query + " reddit", query + " site:github.com"]:
                    for r in ddgs.text(v, max_results=4):
                        u = r.get("href") or r.get("url")
                        if u and u not in seen:
                            seen[u] = True
                            results.append({"title": r.get("title", ""), "url": u, "snippet": (r.get("body") or "")[:400], "backend": "ddgs-variant"})
        except Exception:
            pass
    for r in results: r["category"] = _cat(r.get("url", ""))
    # sort: real results first, errors last
    real = [r for r in results if r.get("url")]
    err = [r for r in results if not r.get("url")]
    top = real[:max_sources]
    details = []
    for idx, r in enumerate(top, 1):
        details.append({"n": idx, "title": r["title"], "url": r["url"], "category": r["category"],
                        "backend": r.get("backend", ""), "snippet": r.get("snippet", ""),
                        "content": _fetch_text(r["url"], 4000)})
    lines = [f"# Deep Internet Research (multi-backend): {query}", f"Date: {datetime.now().isoformat(timespec='seconds')}",
             f"Backends: {', '.join(sorted({r.get('backend','?') for r in top}))}",
             f"Sources found: {len(real)}, fetched: {len(details)}", ""]
    for d in details:
        lines += [f"## [{d['n']}] {d['title']} ({d['category']} | {d['backend']})", f"URL: {d['url']}",
                  f"Snippet: {d['snippet']}", "Content excerpt:", d["content"][:3000], ""]
    if err:
        lines += ["## Errors / skipped"] + [f"- {e['title']}: {e['snippet']}" for e in err] + [""]
    lines += ["## Synthesis guidance", "Synthesize the above sources into: (1) key findings, (2) consensus/disagreement, (3) notable gaps, (4) citations with [n] markers. Do NOT fabricate beyond the excerpts."]
    return "\n".join(lines)

tool = StructuredTool.from_function(
    func=run, name="deep_internet_research",
    description="Full internet researcher meta-tool: fans out searches across DuckDuckGo, Bing, SearXNG (public instances), Wikipedia, GitHub, and Reddit; categorizes results (repo/forum/news/reference/web), fetches and extracts full content from top sources, and returns a structured report with citations.",
    args_schema=_Args,
)

# ---------- additional backends (v3) ----------
def _arxiv(query, max_results=5):
    out = []
    try:
        with httpx.Client(timeout=25, follow_redirects=True, headers=UA) as c:
            r = c.get("http://export.arxiv.org/api/query", params={
                "search_query": f"all:{query}", "max_results": max_results, "sortBy": "relevance", "sortOrder": "descending"})
            txt = r.text
        import xml.etree.ElementTree as ET
        root = ET.fromstring(txt)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns)[:max_results]:
            title = " ".join((entry.findtext("a:title", "", ns) or "").split())
            url = ""
            for link in entry.findall("a:link", ns):
                if link.get("type") == "text/html": url = link.get("href", ""); break
            if not url:
                link = entry.find("a:id", ns)
                url = link.text if link is not None else ""
            summary = " ".join((entry.findtext("a:summary", "", ns) or "").split())
            if url:
                out.append({"title": title, "url": url, "snippet": summary[:400], "backend": "arxiv"})
    except Exception as e:
        out.append({"title": "[arxiv error]", "url": "", "snippet": str(e)[:200], "backend": "arxiv"})
    return out

def _hackernews(query, max_results=5):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get("https://hn.algolia.com/api/v1/search", params={"query": query, "hitsPerPage": max_results})
            data = r.json()
        for hit in data.get("hits", []):
            url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
            title = hit.get("title") or hit.get("story_title") or ""
            if url and title:
                out.append({"title": title, "url": url,
                            "snippet": (hit.get("comment_text") or hit.get("story_text") or "")[:400],
                            "backend": "hackernews"})
    except Exception as e:
        out.append({"title": "[hackernews error]", "url": "", "snippet": str(e)[:200], "backend": "hackernews"})
    return out

def _stackexchange(query, max_results=5):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get("https://api.stackexchange.com/2.3/search/advanced", params={
                "order": "desc", "sort": "votes", "q": query, "site": "stackoverflow",
                "filter": "withbody", "pagesize": max_results})
            data = r.json()
        for item in data.get("items", []):
            url = item.get("link") or ""
            if url:
                body = re.sub(r"<[^>]+>", " ", item.get("body", ""))
                body = re.sub(r"\s+", " ", body)
                out.append({"title": item.get("title", ""), "url": url, "snippet": body[:400], "backend": "stackexchange"})
    except Exception as e:
        out.append({"title": "[stackexchange error]", "url": "", "snippet": str(e)[:200], "backend": "stackexchange"})
    return out

def _openalex(query, max_results=5):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get("https://api.openalex.org/works", params={"search": query, "per-page": max_results})
            data = r.json()
        for item in data.get("results", []):
            url = item.get("doi") or item.get("id") or ""
            if url:
                loc = item.get("primary_location") or {}
                src = (loc.get("source") or {}).get("display_name", "")
                year = item.get("publication_year", "")
                snippet = " ".join(x for x in [src, str(year)] if x)
                out.append({"title": item.get("title", "") or "", "url": url, "snippet": snippet[:400], "backend": "openalex"})
    except Exception as e:
        out.append({"title": "[openalex error]", "url": "", "snippet": str(e)[:200], "backend": "openalex"})
    return out

def _semantic_scholar(query, max_results=5):
    out = []
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
            r = c.get("https://api.semanticscholar.org/graph/v1/paper/search", params={
                "query": query, "limit": max_results, "fields": "title,url,abstract,year,venue"})
            data = r.json()
        for p in data.get("data", []):
            url = p.get("url") or ""
            if url:
                out.append({"title": p.get("title", ""), "url": url,
                            "snippet": (p.get("abstract") or "")[:400], "backend": "semanticscholar"})
    except Exception as e:
        out.append({"title": "[semanticscholar error]", "url": "", "snippet": str(e)[:200], "backend": "semanticscholar"})
    return out
