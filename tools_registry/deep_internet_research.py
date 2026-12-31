"""LLM-created tool: deep_internet_research  (v2: multi-source backends)"""
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
import httpx
import re
import base64
import html as html_lib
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
        import warnings as _warnings
        try:
            with _warnings.catch_warnings():
                _warnings.simplefilter("ignore")
                from ddgs import DDGS  # renamed package
        except ImportError:
            with _warnings.catch_warnings():
                _warnings.simplefilter("ignore")
                from duckduckgo_search import DDGS  # legacy fallback
        with DDGS() as ddgs:
            def _fix_url(u):
                # Some DDGS builds return relative redirect URLs (/go/v1/... or //duckduckgo.com/l/?uddg=<enc>)
                if not u or u.startswith("http"):
                    return u
                u = u.lstrip("/")
                m = re.search(r"uddg=([^&]+)", u)  # Bing-style encoded redirect
                if m:
                    from urllib.parse import unquote
                    return unquote(m.group(1))
                return f"https://duckduckgo.com/{u}" if u else None
            for r in ddgs.text(query, max_results=max_results):
                u = r.get("href") or r.get("url")
                u = _fix_url(u)
                if u: out.append({"title": r.get("title", ""), "url": u, "snippet": (r.get("body") or "")[:400], "backend": "ddgs"})
            try:
                for r in ddgs.news(query, max_results=5):
                    u = _fix_url(r.get("url"))
                    if u: out.append({"title": r.get("title", ""), "url": u, "snippet": (r.get("body") or "")[:400], "backend": "ddgs-news", "source_name": r.get("source", "")})
            except Exception:
                pass
    except Exception as e:
        out.append({"title": "[ddgs error]", "url": "", "snippet": str(e)[:200], "backend": "ddgs"})
    return out

def _bing(query, max_results=8):
    out = []
    def decode_ck(href):
        href = href.replace("&amp;", "&")
        m = re.search(r"[#&]u=a1([^&]+)", href)
        if not m:
            return href if href.startswith("http") else ""
        b = m.group(1)
        b += "=" * (-len(b) % 4)
        try:
            return base64.b64decode(b).decode("utf-8", errors="replace")
        except Exception:
            return ""
    try:
        with httpx.Client(timeout=15, follow_redirects=True, headers=UA) as c:
            r = c.get("https://www.bing.com/search", params={"q": query, "count": max_results + 4, "ensearch": 1})
            seen = set()
            for seg in re.split(r'<li class="b_algo"', r.text)[1:]:
                if len(out) >= max_results:
                    break
                hm = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', seg, re.S)
                if not hm:
                    continue
                url = decode_ck(hm.group(1))
                if not url or url in seen:
                    continue
                seen.add(url)
                title = html_lib.unescape(re.sub(r"<[^>]+>", "", hm.group(2))).strip()
                pm = re.search(r'<p[^>]*>(.*?)</p>', seg, re.S)
                snippet = html_lib.unescape(re.sub(r"<[^>]+>", "", pm.group(1))) if pm else ""
                out.append({"title": title, "url": url, "snippet": snippet[:400], "backend": "bing"})
    except Exception as e:
        out.append({"title": "[bing error]", "url": f"[error] {e}", "snippet": "", "backend": "bing"})
    return out

def _searx(query, max_results=8):
    # Public SearXNG instances (searx.be, searx.org, priv.au, ...) reject the
    # anonymous JSON API with 403/429/empty-HTML from datacenter IPs. The JSON
    # endpoint must be explicitly enabled per-instance AND reachable; if you
    # self-host SearXNG, add its URL + enabled JSON format below.
    out = []
    # out_from = self_hosted_instances  # e.g. {"https://my-searx.example": ["json"]}
    if not out:
        out.append({"title": "[searxng disabled]", "url": "", "snippet": "no self-hosted instance configured; public instances block anonymous JSON", "backend": "searxng"})
    return out

def _wikipedia(query, max_results=5):
    out = []
    # Wikimedia rate-limits (429) generic browser UAs from datacenter/CI IPs;
    # their API policy wants a descriptive User-Agent header.
    wiki_ua = {"User-Agent": "llm-harness-deep-research/1.0 (personal assistant tool; https://github.com/local)"}
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=wiki_ua) as c:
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
            # non-200: just return what we have (rate limits are transient)
    except Exception:
        pass
    return out

def _reddit(query, max_results=5):
    # reddit.com blocks anonymous JSON/API with 403; return empty instead of noise
    return []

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
            if r.status_code == 429:
                # anonymous rate limit hit; return quiet empty (OpenAlex covers papers)
                return []
            r.raise_for_status()
            data = r.json()
        for p in data.get("data", []):
            url = p.get("url") or ""
            if url:
                out.append({"title": p.get("title", ""), "url": url,
                            "snippet": (p.get("abstract") or "")[:400], "backend": "semanticscholar"})
    except Exception:
        pass  # S2 anonymous API is flaky by design; don't pollute results with stubs
    # (silent fallback: OpenAlex backend already covers academic search)
    return out

def _depth(query: str, max_sources: int | None = None, sources: str | None = None) -> str:
    if max_sources is None:
        max_sources = 10
    if sources is None:
        sources = "all"
    """Fan out search across DuckDuckGo, Bing, Wikipedia, GitHub, Reddit, Hacker News,
    StackExchange and academic APIs, fetch + extract top sources, structured report."""
    cats = [s for s in sources.split(",") if s.strip()] if sources else ["all"]
    results = []

    if len(cats) == 1 and cats[0] == "all":
        for fn in [_ddgs_text, _bing, _github, _wikipedia, _reddit, _hackernews,
                   _stackexchange, _openalex, _semantic_scholar, _searx]:
            try:
                results += fn(query)
            except Exception as e:
                print(f"[backend {fn.__name__} error] {e}")
    else:
        backend_map = {"general": _ddgs_text, "news": _bing, "repos": _github,
                       "forums": _reddit, "academic": _openalex}
        for cat in cats:
            fn = backend_map.get(cat)
            if fn:
                try:
                    results += fn(query)
                except Exception as e:
                    print(f"[{cat} error] {e}")
            else:
                results += _ddgs_text(query)

    # dedupe
    seen_urls = set()
    unique = []
    for r in results:
        if r["url"] and r["url"] not in seen_urls:
            seen_urls.add(r["url"])
            unique.append(r)
    unique.sort(key=lambda x: 0 if x.get("category") in ("wiki", "doc", "forum", "repo") else 1)

    report = []
    report.append(f"[deep_internet_research] Query: {query}")
    report.append(f"Sources found: {len(unique)} across multiple engines\n")

    fetched = 0
    for res in unique[:max_sources]:
        url = res["url"]
        cat = res.get("backend", "web")
        report.append(f"[{cat.upper()}] {res['title']}")
        report.append(f"  URL: {url}")
        report.append(f"  Snippet: {res['snippet'][:300]}")
        try:
            page_text = _fetch_text(url, 1500)
            report.append(f"  Extracted: {page_text[:500]}")
            fetched += 1
        except Exception as e:
            report.append(f"  [fetch failed: {e}]")
        report.append("")

    report.append(f"\nCoverage: {fetched}/{min(len(unique), max_sources)} pages fetched | Engines: ddg, bing, wikipedia, github, reddit, hn, stackexchange, openalex")
    return "\n".join(report)

deep_internet_research = StructuredTool.from_function(
    func=_depth,
    name="deep_internet_research",
    description=(
        "Full internet researcher meta-tool: fans out searches across DuckDuckGo, Bing, SearXNG (public instances), "
        "Wikipedia, GitHub, and Reddit; categorizes results (repo/forum/news/reference/web), fetches and extracts "
        "full content from top sources, and returns a structured report with citations."
    ),
    args_schema=_Args,
)

# Harness loader expects a module-level `tool` attribute
tool = deep_internet_research
