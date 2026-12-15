"""Reminders: the model schedules messages that pop up on the user's screen at a given time.

Gated like the Workspace: models are offered one small tool, `open_reminders`; calling it restarts
the request with set_reminder / list_reminders / cancel_reminder available (see Orchestrator._completion).
The model only names a time ("in 30 minutes", "tomorrow 09:00"); app/reminders.py does the date
math, and the resolved absolute time is echoed back so a mistake is visible. Reminders are kept in
the shared store and fired by the background service (app/daemon.py), even after the assistant is
closed. If speech is enabled the message is recorded when the reminder is set, so nothing heavy has
to run at the due time. This group only creates reminders (a message), never self-activation:
for that see schedule_task.py.
"""
from __future__ import annotations

import datetime
import time

from .. import reminders
from .base import Tool, ToolError

GROUP = "reminders"


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class OpenReminders(Tool):
    name = "open_reminders"
    description = ("Call this FIRST whenever the user wants to set, see or cancel a reminder or "
                   "timer. It gives you the reminder tools. Takes no arguments. Do not call it "
                   "for anything else.")
    unlocks = GROUP
    hint = "call it first to set or cancel reminders"
    router_hint = ("Requests to set, list or cancel reminders or timers must be delegated: only "
                   "\"basic\" and \"deep\" can do that, you cannot.")
    default_access = ("basic", "deep")
    defaults = {"max_pending": 20, "max_message_chars": 500, "record_audio": 1, "min_lead_s": 5}
    setting_help = {
        "max_pending": "most reminders waiting at once",
        "max_message_chars": "longest reminder message",
        "record_audio": "1 = pre-record the message with text-to-speech when speech is enabled",
        "min_lead_s": "a reminder must be at least this many seconds in the future",
    }

    def status(self, args):
        return "Opening reminders…"

    def run(self, args, settings):
        store = reminders.open_store()
        now = datetime.datetime.now()
        off = ("The user has switched the reminder service off, so reminders cannot be set right now.\n"
               if reminders.switched_off(store.folder) else "")
        return ("Reminders are open. Current time: " + reminders.describe(now.timestamp()) + ".\n" + off +
                "Pending:\n" + reminders.list_text(store) + "\n"
                "Use set_reminder(message, when) to add one, cancel_reminder(id) to remove one. "
                "'when' can be 'in 30 minutes', 'tomorrow 09:00', 'monday 14:30' or '2026-12-13 15:00'. "
                "Then tell the user briefly what you set.")


class _ReminderTool(Tool):
    group = GROUP


class SetReminder(_ReminderTool):
    name = "set_reminder"
    description = ("Set a reminder: at the given time a window with your message appears on the "
                   "user's screen (and is read aloud if speech is on), even if the assistant is closed. "
                   "Write the message as you would say it to the user.")
    parameters = {"type": "object", "properties": {
        "message": {"type": "string", "description": "What to tell the user, in a sentence or two."},
        "when": {"type": "string", "description": "When: 'in 30 minutes', 'tomorrow 09:00', 'monday 14:30', '2026-12-13 15:00'."},
        "title": {"type": "string", "description": "Short window title (optional)."},
        "repeat": {"type": "string", "description": "daily, weekdays or weekly (optional)."}},
        "required": ["message", "when"]}

    def status(self, args):
        return "Setting a reminder…"

    def run(self, args, settings):
        return self.run_ctx(args, settings, {})

    def run_ctx(self, args, settings, context):
        message = str(args.get("message") or "").strip()
        if not message:
            raise ToolError("Missing 'message'.")
        if not str(args.get("when") or "").strip():
            raise ToolError("Missing 'when'. " + reminders.ACCEPTED_TIMES)
        limit = max(20, _int(settings.get("max_message_chars"), 500))
        if len(message) > limit:
            raise ToolError(f"The message is too long ({limit} characters at most). Shorten it.")
        repeat = str(args.get("repeat") or "").strip().lower()
        if repeat not in ("", "daily", "weekdays", "weekly"):
            raise ToolError("'repeat' must be daily, weekdays or weekly.")
        try:
            due = reminders.parse_when(str(args["when"]), datetime.datetime.now()).timestamp()
        except ValueError as exc:
            raise ToolError(str(exc))
        now = time.time()
        if due < now + _int(settings.get("min_lead_s"), 5):
            raise ToolError(f"That time is in the past or too close. It is now {reminders.describe(now)}.")
        store = reminders.open_store()
        if reminders.switched_off(store.folder):
            raise ToolError("The user switched the reminder service off. Tell them to type /reminders on.")
        if len(store.pending("reminder")) >= max(1, _int(settings.get("max_pending"), 20)):
            raise ToolError("Too many reminders are already waiting. Cancel one first.")
        item = store.add(kind="reminder", due=due, message=message, repeat=repeat,
                         title=str(args.get("title") or "").strip()[:60] or "Reminder",
                         created_by=context.get("role", "?"))
        if _int(settings.get("record_audio"), 1):
            reminders.request_audio(store, item)
        service = reminders.ensure_daemon(reminders.current_config())
        extra = f", repeating {repeat}" if repeat else ""
        warn = "" if service in ("running", "started") else " (the reminder service is off, so it will not fire yet)"
        return (f"Reminder #{item['id']} set for {reminders.describe(due)}{extra}: \"{message}\"{warn}. "
                "The user will see it on screen at that time.")


class ListReminders(_ReminderTool):
    name = "list_reminders"
    description = "List the reminders that are waiting, with their numbers."

    def run(self, args, settings):
        return reminders.list_text(reminders.open_store())


class CancelReminder(_ReminderTool):
    name = "cancel_reminder"
    description = "Cancel a waiting reminder by its number (see list_reminders)."
    parameters = {"type": "object", "properties": {
        "id": {"type": "integer", "description": "The reminder's number."}}, "required": ["id"]}

    def run(self, args, settings):
        try:
            item_id = int(str(args.get("id")).lstrip("#"))
        except ValueError:
            raise ToolError("Missing or invalid 'id'.")
        store = reminders.open_store()
        item = store.get(item_id)
        if item is None or item["kind"] != "reminder":  # Tasks are only cancelled by the user (/cancel).
            raise ToolError(f"There is no waiting reminder with number {item_id}.")
        if store.cancel(item_id) is None:
            raise ToolError(f"Reminder {item_id} is not waiting any more.")
        return f"Cancelled reminder #{item_id}. Still waiting:\n{reminders.list_text(store)}"


TOOLS = [OpenReminders(), SetReminder(), ListReminders(), CancelReminder()]
