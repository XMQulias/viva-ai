"""Bridge from tools (worker thread) to the UI (Tk thread) for showing windows.

Tk is not thread-safe, so a tool never creates a window itself: it hands a WindowSpec to
show(), which passes it to whatever handler the UI registered (the UI forwards it through its
event queue). With no handler registered (tests, headless use) windows are simply unavailable.

`pending` counts requests handed over but not yet opened, so a runaway model cannot queue
an endless stream of windows: show() refuses once `limit` are waiting.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field


class PresenterError(RuntimeError):
    """The window could not be queued. The message is shown to the model."""


@dataclass
class WindowSpec:
    kind: str            # "text" or "image"
    title: str
    content: str         # the text to show, or the path of an image file
    key: str             # same key = same window: showing it again refreshes it in place
    options: dict = field(default_factory=dict)  # tool settings, captured when the tool was called


_lock = threading.Lock()
_handler = None
_pending = 0


def set_handler(handler):
    """Register (or with None, remove) the function that receives window requests."""
    global _handler, _pending
    with _lock:
        _handler, _pending = handler, 0


def available() -> bool:
    return _handler is not None


def show(spec: WindowSpec, limit: int):
    """Queue a window. Raises PresenterError if there is no display or too many are waiting."""
    global _pending
    with _lock:
        if _handler is None:
            raise PresenterError("no screen is available to show windows on")
        if _pending >= max(1, limit):
            raise PresenterError("too many windows are already waiting to open; do not open more")
        _pending += 1
        handler = _handler
    handler(spec)


def done():
    """The UI calls this once a queued window has been opened."""
    global _pending
    with _lock:
        _pending = max(0, _pending - 1)
