"""Safe HTTP helper shared by the web tools (module name starts with _ so it is not
treated as a tool). Pages are untrusted and the model decides which URLs to open, so this
refuses anything that is not a public internet address: otherwise a malicious page could
tell the model to open http://localhost:1234 (LM Studio's own API) or other LAN devices."""
from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .base import ToolError

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"


@dataclass
class Fetched:
    body: bytes
    content_type: str
    charset: str | None
    url: str  # Final URL after redirects.

    def text(self) -> str:
        return self.body.decode(self.charset or "utf-8", errors="replace")


def check_public_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolError("Only http:// and https:// URLs are allowed.")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ToolError(f"Could not resolve host {parts.hostname}.") from None
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ToolError("Refusing to open local or private network addresses.")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)  # A public site must not bounce us to a private one.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, data: dict | None = None, timeout: float = 15, max_bytes: int = 1_500_000) -> Fetched:
    check_public_url(url)
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode() if data else None,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.5",
                 "Accept-Language": "en-US,en;q=0.8"})
    try:
        with urllib.request.build_opener(_CheckedRedirects).open(req, timeout=timeout) as resp:
            return Fetched(resp.read(max_bytes), resp.headers.get("Content-Type", ""),
                           resp.headers.get_content_charset(), resp.geturl())
    except urllib.error.HTTPError as exc:
        raise ToolError(f"The site answered with HTTP {exc.code}.") from None
    except ToolError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ToolError(f"Request failed: {exc}") from None
