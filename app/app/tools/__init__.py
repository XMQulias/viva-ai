"""Tool registry: discovers tools in this folder and decides who may use which.

Access rules live in config.json:
    "tools": {"access": {"web_search": {"runner": false, "basic": true, "deep": true}}}
A (tool, role) pair that is missing there falls back to the tool's `default_access`.
The registry reads the live config dict, so changes made in Settings apply immediately.

Gated groups: a tool with `group = "x"` is hidden until the model calls the gateway tool
whose `unlocks = "x"`. Group members have no access rules or settings of their own; they use
their gateway's, so Settings only shows the gateway (see app/tools/workspace.py).
"""
from __future__ import annotations

import importlib
import pkgutil
import sys

from .base import Tool, ToolError

ROLES = ("runner", "basic", "deep")
NO_GROUPS: frozenset = frozenset()


def _discover() -> list[Tool]:
    found = []
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("_") or module_info.name == "base":
            continue
        try:
            module = importlib.import_module(f"{__name__}.{module_info.name}")
            found.extend(getattr(module, "TOOLS", []))
        except Exception as exc:  # One broken tool file must not take the app down.
            print(f"[tools] could not load {module_info.name}: {exc}", file=sys.stderr)
    return found


class ToolRegistry:
    def __init__(self, config):
        self.config = config
        self.tools: dict[str, Tool] = {t.name: t for t in _discover()}

    def _cfg(self) -> dict:
        return self.config.get("tools") or {}

    # ---- groups -----------------------------------------------------------

    def _gateway_of(self, tool: Tool):
        """The gateway tool that unlocks `tool`'s group (None for ungrouped tools)."""
        if not tool.group:
            return None
        return next((t for t in self.tools.values() if t.unlocks == tool.group), None)

    def configurable(self) -> list[Tool]:
        """Tools that have their own access rules and settings (what Settings lists)."""
        return [t for t in self.tools.values() if not t.group]

    def gateway_for(self, name: str, role: str):
        """The gateway Tool called `name` if `role` may use it, otherwise None."""
        tool = self.tools.get(name)
        return tool if tool is not None and tool.unlocks and self.allowed(role, name) else None

    def gateways_for(self, role: str) -> list[Tool]:
        return [t for t in self.tools.values() if t.unlocks and self.allowed(role, t.name)]

    def unlock(self, name: str, args: dict, role: str):
        """Run a gateway tool. Returns (group, note) on success, or (None, error text)."""
        tool = self.gateway_for(name, role)
        if tool is None:
            return None, f"Error: tool '{name}' is not available."
        try:
            note = tool.run(args, self.settings_for(tool))
        except ToolError as exc:
            return None, f"Error: {exc}"
        except Exception as exc:
            return None, f"Error: {name} failed unexpectedly ({type(exc).__name__}: {exc})"
        return tool.unlocks, self._limit(note)

    def gateway_named_for(self, group: str):
        """The gateway tool that opens `group`, whoever may use it (None if there is none)."""
        return next((t for t in self.tools.values() if t.unlocks == group), None)

    def open_group(self, group: str, role: str):
        """Open a group for `role` without the model asking (what /ws does).
        Returns (group, note) like unlock(), or (None, error text)."""
        gate = next((t for t in self.gateways_for(role) if t.unlocks == group), None)
        if gate is None:
            return None, f"Error: '{group}' is not available to {role}."
        return self.unlock(gate.name, {}, role)

    # ---- access and settings ---------------------------------------------

    def settings_for(self, tool: Tool) -> dict:
        owner = self._gateway_of(tool) or tool  # Group members share their gateway's settings.
        overrides = (self._cfg().get("settings") or {}).get(owner.name) or {}
        values = {**owner.defaults, **overrides}
        for key, (other_name, other_key) in tool.inherits.items():
            other = self.tools.get(other_name)
            if other is not None and other is not tool:
                values[key] = self.settings_for(other).get(other_key)
        return values

    def allowed(self, role: str, name: str) -> bool:
        tool = self.tools.get(name)
        if tool is None:
            return False
        owner = self._gateway_of(tool) if tool.group else tool
        if owner is None:  # A group with no gateway can never be unlocked.
            return False
        configured = ((self._cfg().get("access") or {}).get(owner.name) or {}).get(role)
        ticked = bool(configured) if configured is not None else role in owner.default_access
        return ticked and owner.enabled_for(role, self.settings_for(owner))

    def _in_only(self, tool: Tool, only) -> bool:
        """True if `tool` is on the whitelist `only` (None = no whitelist). Members of a group are
        on it when their gateway is. Used to restrict what a scheduled task may do."""
        if only is None or tool.name in only:
            return True
        gate = self._gateway_of(tool)
        return gate is not None and gate.name in only

    def for_role(self, role: str, unlocked=NO_GROUPS, only=None) -> list[Tool]:
        """Tools to offer `role` now: group members only once unlocked, and a gateway
        only until its group is unlocked."""
        return [t for t in self.tools.values()
                if self.allowed(role, t.name)
                and (not t.group or t.group in unlocked)
                and not (t.unlocks and t.unlocks in unlocked)
                and self._in_only(t, only)]

    def specs_for(self, role: str, unlocked=NO_GROUPS, only=None) -> list[dict]:
        return [t.spec_for(self.settings_for(t)) for t in self.for_role(role, unlocked, only)]

    def redirect_for(self, name: str, role: str, only=None):
        """(target_role, groups) if `name` is a fake tool `role` may use, else None. Only the
        Runner gets fake tools: Basic/Deep are what they redirect TO."""
        tool = self.tools.get(name)
        if role != "runner" or tool is None or not self.allowed(role, name) or not self._in_only(tool, only):
            return None
        return tool.redirect(self.settings_for(tool))

    def max_rounds(self) -> int:
        return max(0, int(self._cfg().get("max_rounds", 4)))

    def status_for(self, name: str, args: dict) -> str:
        tool = self.tools.get(name)
        return tool.status(args) if tool else f"Using {name}…"

    def _limit(self, result: str) -> str:
        limit = int(self._cfg().get("max_result_chars", 4000))  # Global context safety net.
        return result if len(result) <= limit else result[:limit].rstrip() + "\n[result truncated]"

    def run(self, name: str, args: dict, role: str, unlocked=NO_GROUPS, only=None, context=None) -> str:
        """Execute a tool call from a model. Never raises: errors become text the model sees.
        `only` restricts the call to a whitelist of tool names; `context` is passed to run_ctx()."""
        if not self.allowed(role, name) or not self._in_only(self.tools[name], only):
            return f"Error: tool '{name}' is not available."  # Models can hallucinate tools.
        tool = self.tools[name]
        if tool.group and tool.group not in unlocked:
            gate = self._gateway_of(tool)
            return f"Error: '{name}' is locked. Call {gate.name} first."
        try:
            result = tool.run_ctx(args, self.settings_for(tool), context or {"role": role, "used_tools": []})
        except ToolError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            return f"Error: {name} failed unexpectedly ({type(exc).__name__}: {exc})"
        return self._limit(result)
