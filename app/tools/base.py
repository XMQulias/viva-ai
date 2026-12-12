"""Base class every tool derives from, plus the error type tools raise."""
from __future__ import annotations


class ToolError(RuntimeError):
    """A problem the model should be told about (bad URL, blocked, no results...).

    The message is sent back to the model as the tool result, so keep it short and clear.
    """


class Tool:
    """To add a tool: create app/tools/my_tool.py, subclass Tool, and end the file with
    `TOOLS = [MyTool()]`. It is discovered automatically, appears in Settings, and can be
    given to any of runner / basic / deep via config.json -> tools -> access."""

    name = ""                           # Identifier the model calls, e.g. "web_search".
    description = ""                    # Tells the model WHEN to use the tool. Keep it short.
    parameters = {"type": "object", "properties": {}}  # JSON schema of the arguments.
    default_access = ("basic", "deep")  # Roles that get it until config.json says otherwise.
    defaults: dict = {}                 # Tunable settings; the types here are used by Settings.
    setting_help: dict = {}             # Optional short help text per setting key.

    # ---- gated tool groups ("gateway" pattern) ----------------------------------------
    # A group of tools stays hidden (costs the model no context) until the model calls the
    # group's gateway tool. Then the request is restarted from scratch with the group's tools
    # added, so the model never sees its tool list change mid-answer (see Orchestrator).
    group = None        # Member tool: name of the group it belongs to; hidden until unlocked.
                        # Members take their per-role access and settings from the gateway.
    unlocks = None      # Gateway tool: name of the group it opens. run() returns a short
                        # note that is added to the system prompt of the restarted request.
    hint = ""           # Optional few words shown after the tool's name in the system prompt.
    router_hint = ""    # Gateway only: a line for Runner's routing prompt, used when Runner
                        # lacks the gateway but Basic/Deep have it (so it delegates correctly).

    def run(self, args: dict, settings: dict) -> str:
        """Do the work and return plain text for the model. Raise ToolError on failure.
        `settings` is `defaults` overridden by config.json -> tools -> settings -> <name>."""
        raise NotImplementedError

    def status(self, args: dict) -> str:
        """Text for the UI status line while this call runs."""
        return f"Using {self.name}…"

    def spec(self) -> dict:
        """The OpenAI-style tool definition sent to LM Studio."""
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}
