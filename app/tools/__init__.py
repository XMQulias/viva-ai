"""Tool registry: discovers tools in this folder and decides who may use which.

Access rules live in config.json:
    "tools": {"access": {"web_search": {"runner": false, "basic": true, "deep": true}}}
A (tool, role) pair that is missing there falls back to the tool's `default_access`.
The registry reads the live config dict, so changes made in Settings apply immediately.
"""
from __future__ import annotations

import importlib
import pkgutil
import sys

from .base import Tool, ToolError

ROLES = ("runner", "basic", "deep")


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

    def settings_for(self, tool: Tool) -> dict:
        overrides = (self._cfg().get("settings") or {}).get(tool.name) or {}
        return {**tool.defaults, **overrides}

    def allowed(self, role: str, name: str) -> bool:
        tool = self.tools.get(name)
        if tool is None:
            return False
        configured = ((self._cfg().get("access") or {}).get(name) or {}).get(role)
        return bool(configured) if configured is not None else role in tool.default_access

    def for_role(self, role: str) -> list[Tool]:
        return [t for t in self.tools.values() if self.allowed(role, t.name)]

    def specs_for(self, role: str) -> list[dict]:
        return [t.spec() for t in self.for_role(role)]

    def max_rounds(self) -> int:
        return max(0, int(self._cfg().get("max_rounds", 4)))

    def status_for(self, name: str, args: dict) -> str:
        tool = self.tools.get(name)
        return tool.status(args) if tool else f"Using {name}…"

    def run(self, name: str, args: dict, role: str) -> str:
        """Execute a tool call from a model. Never raises: errors become text the model sees."""
        if not self.allowed(role, name):  # Models can hallucinate tools they were not given.
            return f"Error: tool '{name}' is not available."
        tool = self.tools[name]
        try:
            result = tool.run(args, self.settings_for(tool))
        except ToolError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            return f"Error: {name} failed unexpectedly ({type(exc).__name__}: {exc})"
        limit = int(self._cfg().get("max_result_chars", 4000))  # Global context safety net.
        return result if len(result) <= limit else result[:limit].rstrip() + "\n[result truncated]"
