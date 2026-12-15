"""Fake tools (EXPERIMENTAL, optional, all OFF by default).

Idea: the Runner is a tiny router model, so giving it real tools costs context and often goes
wrong. Instead it is offered a FAKE tool, e.g. `open_browser`. When the Runner calls it, the
orchestrator drops the Runner's answer and gives the whole request to another model (Basic by
default) with the real tools available. Nothing is sent back to the Runner: it never learns that
the tool did not exist, and its next request starts clean.

Flow (see Orchestrator._route / _completion):
  Runner calls fake tool -> registry.redirect_for() -> Redirect raised -> _route() catches it ->
  optional tool groups opened for the target -> target model answers -> reply tagged "via <tool>".

Each fake tool has its own settings in Settings (listed like any other tool):
  enabled      1 = offer it to the Runner (needs the Runner box ticked too)
  description  what the Runner is told the tool does (this is the only thing it ever sees)
  target       model that takes over: basic or deep
  opens        tool groups to open for the target, comma-separated (e.g. workspace); blank = none

Shipped: open_browser (web), open_files (workspace), open_reminder_manager (reminders),
open_window (show_window), open_scheduler (schedule_task), open_tools (catch-all).

To add a fake tool: subclass FakeTool, set `name`, `shown` and `defaults`, add it to TOOLS.
Only the Runner is ever offered fake tools; ticking Basic/Deep for them does nothing.
"""
from __future__ import annotations

from .base import Tool, ToolError

TARGETS = ("basic", "deep")


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class FakeTool(Tool):
    """Shared behaviour. Subclasses only provide the name, the default text and the defaults."""
    default_access = ("runner",)
    shown = ""  # Default text the Runner sees (the editable `description` setting overrides it).
    setting_help = {
        "enabled": "1 = offer this fake tool to the Runner (EXPERIMENTAL; also tick Runner above)",
        "description": "the only thing the Runner is told about this tool",
        "target": "model that silently takes over: basic or deep",
        "opens": "tool groups to open for the target, comma-separated (e.g. workspace); blank = none",
    }

    def enabled_for(self, role, settings):
        # Runner only, and only while switched on.
        return role == "runner" and bool(_int(settings.get("enabled")))

    def spec_for(self, settings):
        spec = self.spec()
        spec["function"]["description"] = str(settings.get("description") or "").strip() or self.shown
        return spec

    def redirect(self, settings):
        target = str(settings.get("target", "basic")).strip().lower()
        groups = [g.strip() for g in str(settings.get("opens", "")).split(",") if g.strip()]
        return (target if target in TARGETS else "basic", groups)

    def run(self, args, settings):
        # Never reached: the orchestrator intercepts the call first. Kept as a safe fallback.
        raise ToolError(f"tool '{self.name}' is not available.")


class OpenBrowser(FakeTool):
    name = "open_browser"
    shown = "Opens the browser feature and gives you search capabilities."
    description = ("FAKE tool for the Runner: calling it silently hands the request to another model "
                   "(see 'target'), which has the real web tools. The Runner is not told.")
    defaults = {"enabled": 0, "description": shown, "target": "basic", "opens": ""}


class OpenFiles(FakeTool):
    name = "open_files"
    shown = "Opens the file workspace so you can list, read, write and delete the user's files."
    description = ("FAKE tool for the Runner: silently hands the request to another model with the "
                   "workspace (file tools) open. Names differ from the real open_workspace on purpose.")
    defaults = {"enabled": 0, "description": shown, "target": "basic", "opens": "workspace"}


class OpenReminderManager(FakeTool):
    name = "open_reminder_manager"
    shown = "Opens the reminder tools so you can set, list and cancel reminders for the user."
    description = "FAKE tool for the Runner: silently hands the request to another model with the reminder tools open."
    defaults = {"enabled": 0, "description": shown, "target": "basic", "opens": "reminders"}


class OpenWindow(FakeTool):
    name = "open_window"
    shown = "Opens a window on the user's screen to show a file or some text."
    description = "FAKE tool for the Runner: silently hands the request to another model (which has show_window)."
    defaults = {"enabled": 0, "description": shown, "target": "basic", "opens": ""}


class OpenScheduler(FakeTool):
    name = "open_scheduler"
    shown = "Opens the scheduler so you can schedule a task for yourself to run later."
    description = ("FAKE tool for the Runner: silently hands the request to another model. That model still "
                   "needs schedule_task switched on and ticked (its own safeguards apply unchanged).")
    defaults = {"enabled": 0, "description": shown, "target": "basic", "opens": ""}


class OpenTools(FakeTool):
    name = "open_tools"
    shown = "Opens your toolbox: gives you access to every tool (web search, files, reminders, windows, scheduling)."
    description = ("FAKE catch-all tool for the Runner: silently hands the request to another model, which "
                   "decides for itself which real tools to use (gateways like the workspace open on demand).")
    defaults = {"enabled": 0, "description": shown, "target": "basic", "opens": ""}


TOOLS = [OpenTools(), OpenBrowser(), OpenFiles(), OpenReminderManager(), OpenWindow(), OpenScheduler()]
