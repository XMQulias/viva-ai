"""web_search: DuckDuckGo search without an API key.

Uses DuckDuckGo's plain-HTML endpoint and falls back to its "lite" endpoint. Both are
scraped, so if DuckDuckGo changes its markup or rate-limits you, this is the file to fix
(see _ResultParser). Results are trimmed hard to keep the model's context small.
"""
from __future__ import annotations

import urllib.parse
from html.parser import HTMLParser

from . import _http
from .base import Tool, ToolError

ENDPOINTS = ("https://html.duckduckgo.com/html/", "https://lite.duckduckgo.com/lite/")
SAFESEARCH = {"strict": "1", "moderate": "-1", "off": "-2"}


def _unwrap(href: str) -> str:
    """DuckDuckGo wraps result links as //duckduckgo.com/l/?uddg=<real url>. Undo that."""
    if "uddg=" in href:
        query = urllib.parse.urlsplit(href).query
        real = urllib.parse.parse_qs(query).get("uddg", [""])[0]
        if real:
            return real
    return "https:" + href if href.startswith("//") else href


class _ResultParser(HTMLParser):
    """Collects (title, url, snippet) from both DDG page layouts. The two layouts only
    differ in CSS class names, so one parser handles both."""
    LINK_CLASSES = {"result__a", "result-link"}
    SNIPPET_CLASSES = {"result__snippet", "result-snippet"}

    def __init__(self):
        super().__init__()
        self.results: list[dict] = []
        self._field = None   # "title" / "snippet" while inside that element
        self._tag = None     # Tag name that will close it

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "a" and classes & self.LINK_CLASSES:
            self.results.append({"title": "", "url": _unwrap(attrs.get("href") or ""), "snippet": ""})
            self._field, self._tag = "title", tag
        elif classes & self.SNIPPET_CLASSES and self.results:
            self._field, self._tag = "snippet", tag

    def handle_endtag(self, tag):
        if self._field and tag == self._tag:
            self._field = self._tag = None

    def handle_data(self, data):
        if self._field:
            self.results[-1][self._field] += data


def parse_results(page: str) -> list[dict]:
    parser = _ResultParser()
    parser.feed(page)
    clean = []
    for r in parser.results:
        host = urllib.parse.urlsplit(r["url"]).hostname or ""
        if not r["url"].startswith("http") or host.endswith("duckduckgo.com"):
            continue  # Ads and DDG-internal links.
        clean.append({k: " ".join(v.split()) for k, v in r.items()})
    return clean


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


class WebSearch(Tool):
    name = "web_search"
    description = ("Search the web (DuckDuckGo) for current or factual information you do not "
                   "already know. Returns a few titles, URLs and short snippets.")
    parameters = {"type": "object", "properties": {
        "query": {"type": "string", "description": "Search keywords, like you would type into a search engine."}},
        "required": ["query"]}
    defaults = {"max_results": 5, "snippet_chars": 250, "region": "wt-wt", "safesearch": "moderate",
                "timeout_seconds": 15}
    setting_help = {"region": "DuckDuckGo region code, e.g. wt-wt (none), us-en, rs-sr",
                    "safesearch": "strict, moderate or off"}

    def status(self, args):
        return f"Searching the web: {str(args.get('query', ''))[:60]}"

    def run(self, args, settings):
        query = str(args.get("query", "")).strip()
        if not query:
            raise ToolError("Missing 'query'.")
        limit = max(1, min(10, int(settings["max_results"])))
        timeout = float(settings["timeout_seconds"])
        form = {"q": query, "kl": str(settings["region"])}
        safe = SAFESEARCH.get(str(settings["safesearch"]).lower())
        blocked = False
        for endpoint in ENDPOINTS:  # Second endpoint is a fallback if the first yields nothing.
            data = dict(form, **({"kp": safe} if safe and "html." in endpoint else {}))
            try:
                page = _http.fetch(endpoint, data=data, timeout=timeout).text()
            except ToolError:
                continue
            results = parse_results(page)
            if results:
                lines = []
                for i, r in enumerate(results[:limit], 1):
                    lines.append(f"{i}. {_cut(r['title'], 100)}\n   {r['url']}\n   "
                                 f"{_cut(r['snippet'], int(settings['snippet_chars']))}")
                return "\n".join(lines)
            blocked = blocked or "anomaly" in page or "captcha" in page.lower()
        if blocked:
            raise ToolError("DuckDuckGo is temporarily blocking automated searches. Try again later.")
        return "No results found."


TOOLS = [WebSearch()]
