"""fetch_page: download a web page and return only its readable text, trimmed.

Pages are huge compared to a local model's context, so the text is stripped of scripts,
menus, footers and short fragments, preferring the <main>/<article> content, then cut to
`max_chars`. The model can read further with the `start` argument.
"""
from __future__ import annotations

import urllib.parse
from html.parser import HTMLParser

from . import _http
from .base import Tool, ToolError

SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "nav", "header",
             "footer", "aside", "form", "button", "select", "head"}
BLOCK_TAGS = {"p", "div", "section", "article", "main", "li", "tr", "br", "pre", "blockquote",
              "table", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
MAIN_TAGS = {"main", "article"}
MIN_WORDS = 4  # Shorter lines are almost always menus, buttons or labels.


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ""
        self.lines: list[tuple[str, bool]] = []  # (text, inside <main>/<article>)
        self._cur: list[str] = []
        self._skip = 0
        self._main = 0
        self._heading = 0
        self._in_title = False

    def _flush(self):
        text = " ".join("".join(self._cur).split())
        self._cur = []
        if not text:
            return
        if self._heading:
            text = "## " + text
        elif len(text.split()) < MIN_WORDS:
            return
        self.lines.append((text, self._main > 0))

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in SKIP_TAGS:
            self._skip += 1
        if tag in BLOCK_TAGS:
            self._flush()
        if tag in MAIN_TAGS:
            self._main += 1
        if tag in HEADINGS:
            self._heading += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in BLOCK_TAGS:
            self._flush()
        if tag in SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag in MAIN_TAGS and self._main:
            self._main -= 1
        if tag in HEADINGS and self._heading:
            self._heading -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._cur.append(data)

    def text(self) -> str:
        self._flush()
        main = [t for t, in_main in self.lines if in_main]
        chosen = main if sum(len(t) for t in main) >= 400 else [t for t, _ in self.lines]
        seen, out = set(), []
        for line in chosen:  # Drop repeated lines (cookie banners, duplicated blocks).
            if line not in seen:
                seen.add(line)
                out.append(line)
        return "\n".join(out)


class FetchPage(Tool):
    name = "fetch_page"
    description = ("Open a web page URL (for example from web_search results) and return its "
                   "main text. Long pages are cut; use 'start' to continue reading.")
    parameters = {"type": "object", "properties": {
        "url": {"type": "string", "description": "Full http(s) URL of the page."},
        "start": {"type": "integer", "description": "Character offset to continue from (default 0)."}},
        "required": ["url"]}
    defaults = {"max_chars": 3000, "timeout_seconds": 15}
    setting_help = {"max_chars": "Most page text returned per call; lower = less context used"}

    def status(self, args):
        return f"Reading {urllib.parse.urlsplit(str(args.get('url', ''))).hostname or 'page'}"

    def run(self, args, settings):
        url = str(args.get("url", "")).strip()
        if not url:
            raise ToolError("Missing 'url'.")
        try:
            start = max(0, int(args.get("start") or 0))
        except (TypeError, ValueError):
            start = 0
        limit = max(200, int(settings["max_chars"]))
        page = _http.fetch(url, timeout=float(settings["timeout_seconds"]))
        ctype = page.content_type.lower()
        if "html" in ctype or "xml" in ctype or not ctype:
            extractor = _TextExtractor()
            extractor.feed(page.text())
            text, title = extractor.text(), " ".join(extractor.title.split())
        elif ctype.startswith("text/"):
            text, title = page.text().strip(), ""
        else:
            raise ToolError(f"Unsupported content type: {ctype.split(';')[0]}.")
        if not text:
            raise ToolError("The page has no readable text (it may need JavaScript).")
        total = len(text)
        if start >= total:
            raise ToolError(f"'start' is past the end of the page ({total} characters).")
        end = min(total, start + limit)
        if end < total:  # Cut at a line/sentence boundary near the limit, not mid-word.
            cut = max(text.rfind("\n", start, end), text.rfind(". ", start, end) + 1)
            end = cut if cut > start + limit * 0.6 else end
        header = [title, page.url] if title else [page.url]
        if end < total or start:
            more = f"; call again with start={end} for more" if end < total else ""
            header.append(f"[characters {start}-{end} of {total}{more}]")
        return "\n".join(header) + "\n\n" + text[start:end].strip()


TOOLS = [FetchPage()]
