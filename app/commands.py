"""Prompt commands: words like /ws or /mem typed at the start of a prompt.

    /ws /mem summarise notes.md      ->  commands: ws, mem      request: "summarise notes.md"

Commands can be stacked in any order. Parsing stops at the first word that is not a command,
so "/etc/hosts explain this" is just a prompt. Each command only fills in an `Options`
record; the Orchestrator decides what to do with it, so commands stay tiny.

To add a command: subclass Command, add an instance to COMMANDS at the bottom, and (if it
needs a new kind of effect) add a field to Options and handle it in Orchestrator.ask().
Triggers and other `defaults` show up in Settings automatically; config.json overrides them
under "commands" -> <name>. Settings values are plain text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


class CommandError(RuntimeError):
    """A command was used wrongly. The message is shown to the user as-is."""


@dataclass
class Options:
    """What the commands in a prompt ask for. Later commands override earlier ones."""
    role: str | None = None        # Send straight to this model (skips Runner's routing).
                                   # Images always win: only Deep can see them.
    unlock: list = field(default_factory=list)  # Tool groups to open first (implies a model:
                                   # "basic" unless `role` says otherwise).
    memory: bool | None = None     # True/False: switch session memory on/off.
    forget: bool = False           # Clear session memory.
    require_prompt: str = ""       # Set to the typed trigger if a request must follow it.
    tags: list = field(default_factory=list)    # Shown next to the model name on the answer.


class Command:
    name = ""                          # Key in config.json -> commands, and the Settings label.
    description = ""                   # One line, shown in Settings.
    defaults: dict = {"triggers": ""}  # Editable in Settings; every value is a string.
    setting_help: dict = {}

    def apply(self, opts: Options, settings: dict, token: str) -> None:
        """Record this command's effect in `opts`. `token` is the trigger as typed."""
        raise NotImplementedError

    def validate(self, settings: dict) -> None:
        """Raise ValueError if the values typed in Settings are unusable."""


class Workspace(Command):
    name = "ws"
    description = ("Opens the workspace for this request and sends it straight to a model "
                   "(skipping Runner). Needs a request after it.")
    defaults = {"triggers": "/ws", "model": "basic"}
    setting_help = {"triggers": "comma-separated, each starting with /, e.g. /ws, /workspace",
                    "model": "basic or deep"}

    def apply(self, opts, settings, token):
        opts.role = settings["model"] if settings["model"] in ("basic", "deep") else "basic"
        opts.unlock.append("workspace")  # Group name used by app/tools/workspace.py
        opts.require_prompt = token
        opts.tags.append("workspace")

    def validate(self, settings):
        if settings["model"] not in ("basic", "deep"):
            raise ValueError("The /ws model must be 'basic' or 'deep'.")


class MemoryOn(Command):
    name = "mem"
    description = ("Turns session memory on until the app is closed: later requests see "
                   "recent exchanges. Without a request it only switches memory on.")
    defaults = {"triggers": "/mem"}

    def apply(self, opts, settings, token):
        opts.memory = True


class MemoryOff(Command):
    name = "nomem"
    description = "Turns session memory off and forgets everything remembered so far."
    defaults = {"triggers": "/nomem"}

    def apply(self, opts, settings, token):
        opts.memory = False
        opts.forget = True


class Forget(Command):
    name = "forget"
    description = "Forgets what has been remembered so far (memory stays on if it was on)."
    defaults = {"triggers": "/forget"}

    def apply(self, opts, settings, token):
        opts.forget = True


COMMANDS = [Workspace(), MemoryOn(), MemoryOff(), Forget()]


def _split_triggers(text) -> list[str]:
    return [t.strip().lower() for t in str(text).split(",") if t.strip()]


class CommandRegistry:
    def __init__(self, config, commands=None):
        self.config = config
        self.commands: list[Command] = list(COMMANDS if commands is None else commands)

    def settings_for(self, command: Command) -> dict:
        overrides = (self.config.get("commands") or {}).get(command.name) or {}
        return {**command.defaults, **overrides}

    def triggers(self, command: Command) -> list[str]:
        return _split_triggers(self.settings_for(command)["triggers"])

    def trigger_for(self, name: str) -> str:
        """The first trigger of the command called `name` ('' if it has none)."""
        for command in self.commands:
            if command.name == name:
                return next(iter(self.triggers(command)), "")
        return ""

    def parse(self, text: str):
        """Split a typed prompt into (request, Options)."""
        lookup = {}
        for command in self.commands:
            for trigger in self.triggers(command):
                lookup.setdefault(trigger, command)
        opts, rest = Options(), text.strip()
        while rest.startswith("/"):
            token, _, tail = (re.split(r"(\s+)", rest, maxsplit=1) + ["", ""])[:3]
            command = lookup.get(token.lower())
            if command is None:
                break
            command.apply(opts, self.settings_for(command), token)
            rest = tail.strip()
        return rest, opts

    def validate(self, values: dict) -> None:
        """Check settings typed in the Settings window ({command name: {key: text}}).
        Raises ValueError with a message fit for the user."""
        owner = {}
        for command in self.commands:
            settings = {**command.defaults, **(values.get(command.name) or {})}
            triggers = _split_triggers(settings["triggers"])
            if not triggers:
                raise ValueError(f"Command '{command.name}' needs at least one trigger.")
            for trigger in triggers:
                if not trigger.startswith("/") or len(trigger) < 2 or any(c.isspace() for c in trigger):
                    raise ValueError(f"Trigger '{trigger}' must start with / and contain no spaces.")
                if owner.setdefault(trigger, command.name) != command.name:
                    raise ValueError(f"Trigger '{trigger}' is used by both "
                                     f"'{owner[trigger]}' and '{command.name}'.")
            command.validate(settings)
