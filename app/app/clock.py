"""The current date and time as a line for the system prompt (models cannot know it).

Settings (config.json -> clock): enabled, format (strftime), show_timezone.
"""
from __future__ import annotations

import datetime

from .config import DEFAULTS


def now_text(config: dict, now: datetime.datetime | None = None) -> str:
    """'Current date and time: Saturday 12 December 2026, 14:35 (UTC+01:00).' or '' if disabled."""
    cfg = {**DEFAULTS["clock"], **(config.get("clock") or {})}
    if not cfg["enabled"]:
        return ""
    now = (now or datetime.datetime.now()).astimezone()
    try:
        text = now.strftime(str(cfg["format"]))
    except ValueError:  # A broken format typed in Settings must not break every request.
        text = now.strftime(DEFAULTS["clock"]["format"])
    if cfg["show_timezone"]:
        offset = now.utcoffset() or datetime.timedelta(0)
        minutes = int(offset.total_seconds() // 60)
        sign = "+" if minutes >= 0 else "-"
        text += f" (UTC{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d})"
    return f"Current date and time: {text}."
