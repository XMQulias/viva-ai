"""Session memory: the last few exchanges, kept in RAM for as long as the app is open.

Off by default, because small models do best with a clean slate (set `memory.default_on` in
Settings to change that, or type /mem). Nothing is ever written to disk. Only the plain
text of each exchange is kept (your request without its /commands, and the final answer):
no tool traffic, no reasoning, no image data, so a long session cannot flood the context.

The history is capped by `max_turns` and `max_chars` (oldest exchanges are dropped first),
and one oversized answer is shortened rather than allowed to crowd everything else out.
Limits are read from the live config on every use, so changes in Settings apply at once.
"""
from __future__ import annotations

from .config import DEFAULTS

CUT_MARK = " […cut]"


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:max(0, limit - len(CUT_MARK))].rstrip() + CUT_MARK


class SessionMemory:
    def __init__(self, config):
        self.config = config
        self.enabled = bool(self.settings()["default_on"])  # Only read at startup.
        self.turns: list[tuple[str, str]] = []              # (request, answer), oldest first

    def settings(self) -> dict:
        return {**DEFAULTS["memory"], **(self.config.get("memory") or {})}

    def __len__(self):
        return len(self.turns)

    def clear(self):
        self.turns.clear()

    def add(self, user: str, assistant: str):
        """Remember one finished exchange."""
        cap = max(200, int(self.settings()["max_chars"])) // 2
        self.turns.append((_cut(user, cap), _cut(assistant, cap)))
        self._trim()

    def _trim(self):
        cfg = self.settings()
        del self.turns[:-max(1, int(cfg["max_turns"]))]
        budget = max(200, int(cfg["max_chars"]))
        while len(self.turns) > 1 and sum(len(u) + len(a) for u, a in self.turns) > budget:
            self.turns.pop(0)

    def messages(self, user_fmt=None, assistant_fmt=None) -> list[dict]:
        """The history as chat messages. The optional formatters let the router see past
        exchanges in the same shape it is asked to answer in."""
        self._trim()  # Limits may have been lowered in Settings since the last exchange.
        out = []
        for user, assistant in self.turns:
            out.append({"role": "user", "content": user_fmt(user) if user_fmt else user})
            out.append({"role": "assistant",
                        "content": assistant_fmt(assistant) if assistant_fmt else assistant})
        return out

    def status_text(self) -> str:
        """Short text for the UI status line ('' while memory is off)."""
        if not self.enabled:
            return ""
        n = len(self.turns)
        return f"Memory on · {n} {'exchange' if n == 1 else 'exchanges'}"
