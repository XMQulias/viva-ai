from __future__ import annotations
import datetime
import json
import re
import threading
from dataclasses import dataclass
from .commands import CommandError, CommandRegistry
from .lmstudio import LMStudio, LMStudioError
from .memory import SessionMemory
from .tools import ToolRegistry

# Only Deep is vision-capable, so any request carrying images goes straight to it.
VISION_ROLE = "deep"
DEFAULT_IMAGE_PROMPT = "Describe the attached image."
# When a model opens a gated tool group, results it already gathered are carried into the
# restarted request (they are data, not reasoning). Total size is capped to protect context.
CARRY_LIMIT_CHARS = 6000
BAD_ARGS_HINT = (" (Your tool arguments were not valid JSON: the output was probably cut off. "
                 "Keep each call short; write long files in parts with append=true.)")


@dataclass
class Reply:
    text: str
    model: str  # Role that produced the answer: runner / basic / deep.
    tags: tuple = ()      # Extras that applied, e.g. ("workspace", "memory"); shown with the model.
    notice: bool = False  # True: a short message for the status line (no model was used).


def strip_thinking(text: str) -> str:
    # Reasoning models can leak <think>...</think> into the reply, which would break the
    # router's JSON parsing and clutter answers. Falls back to the raw text if nothing
    # is left after stripping (e.g. the model ran out of tokens while still thinking).
    """Remove reasoning blocks some models put inline in their content."""
    cleaned = text
    if "</think>" in cleaned and "<think>" not in cleaned:
        # Chat templates that open the think block themselves only emit the closing tag.
        cleaned = cleaned.split("</think>", 1)[1]
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.S)
    cleaned = re.sub(r"<think>.*\Z", "", cleaned, flags=re.S)  # Truncated, never closed.
    cleaned = cleaned.strip()
    return cleaned or text.strip()


class Orchestrator:
    def __init__(self, config, client=None, tools=None, commands=None, memory=None):
        self.config = config
        self.client = client or LMStudio(config)
        self.tools = tools or ToolRegistry(config)
        self.commands = commands or CommandRegistry(config)  # /ws, /mem, ... (app/commands.py)
        self.memory = memory or SessionMemory(config)        # Lives as long as this process.
        self.loaded = {}  # Only instances created and tracked by this process.
        self._lock = threading.RLock()  # One request at a time; models are swapped in place.

    # ---- model lifecycle -------------------------------------------------

    def _load(self, role):
        if role in self.loaded:
            return self.loaded[role]
        opts = self.config["model_options"]
        instance = self.client.load_model(
            self.config["models"][role],
            opts.get("context_length", 8192),
            opts.get("flash_attention", True)
        )
        self.loaded[role] = instance
        return instance

    def _unload(self, role):
        instance = self.loaded.pop(role, None)
        if instance:
            self.client.unload_model(instance)

    def startup(self):
        with self._lock:
            self._load("runner")

    def shutdown(self):
        for role in list(self.loaded):
            try:
                self._unload(role)
            except Exception:
                pass

    # ---- helpers ---------------------------------------------------------

    @staticmethod
    def _extract_json(text):
        text = strip_thinking(text)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, re.S)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError:
                    pass
        return None

    @staticmethod
    def _user_content(user_text, images):
        """Plain string for text-only; OpenAI-style content parts when images are present."""
        if not images:
            return user_text
        parts = [{"type": "text", "text": user_text or DEFAULT_IMAGE_PROMPT}]
        parts += [{"type": "image_url", "image_url": {"url": img.data_url()}} for img in images]
        return parts

    def _system_prompt(self, role, system_prompt, unlocked=frozenset(), note="", gathered=()):
        """Build the final system prompt: shared prompt + role prompt, plus a short tool note (and today's date, which models don't know) when this
        role has tools, so it knows when to reach for them. After a gated group was opened,
        `note` (e.g. the workspace listing) and `gathered` tool results are appended."""
        # Optional prompts.shared_system goes to every model (name, tone, language rules).
        shared = self.config["prompts"].get("shared_system", "").strip()
        if shared:
            system_prompt = f"{shared}\n\n{system_prompt}"
        tools = self.tools.for_role(role, unlocked)
        if not tools:
            return system_prompt
        names = ", ".join(f"{t.name} ({t.hint})" if t.hint else t.name for t in tools)
        prompt = (f"{system_prompt}\n\nToday's date is {datetime.date.today().isoformat()}. "
                  f"You can call these tools: {names}. Use a tool only when the request needs "
                  f"it; answer directly otherwise.")
        if note:
            prompt += f"\n\n{note}"
        if gathered:
            prompt += "\n\n" + self._gathered_text(gathered)
        return prompt

    @staticmethod
    def _gathered_text(gathered):
        """Tool results from before a restart, trimmed so they cannot flood the context."""
        each = max(300, CARRY_LIMIT_CHARS // max(1, len(gathered)))
        lines = []
        for name, args, result in gathered:
            result = result if len(result) <= each else result[:each].rstrip() + " […]"
            lines.append(f"[{name} {json.dumps(args, ensure_ascii=False)}]\n{result}")
        return ("Results of tool calls already made for this request (use them; do not repeat "
                "these calls):\n" + "\n\n".join(lines))

    def _router_hints(self):
        """Routing-prompt lines for gated tools that Basic/Deep have but Runner lacks."""
        runner_has = {t.name for t in self.tools.gateways_for("runner")}
        hints = []
        for role in ("basic", "deep"):
            for tool in self.tools.gateways_for(role):
                if tool.name not in runner_has and tool.router_hint and tool.router_hint not in hints:
                    hints.append(tool.router_hint)
        return "\n".join(hints)

    @staticmethod
    def _parse_tool_args(raw):
        if isinstance(raw, dict):
            return raw
        try:
            args = json.loads(raw or "{}")
            return args if isinstance(args, dict) else {}
        except json.JSONDecodeError:
            return {}

    @staticmethod
    def _args_valid(raw):
        """False when the model's tool arguments were not parseable JSON (often cut off)."""
        if isinstance(raw, dict):
            return True
        try:
            return isinstance(json.loads(raw or "{}"), dict)
        except json.JSONDecodeError:
            return False

    def _completion(self, instance, role, system_prompt, user_text, images=(),
                    status=lambda message: None, unlocked=frozenset(), note="", gathered=(),
                    history=()):
        """One model answer, including any tool calls it makes along the way.

        Loop: ask the model -> if it requests tools, run them, add the results to the
        conversation and ask again. After `max_rounds` tool rounds the model is asked once
        more WITHOUT tools so it must answer with what it has.

        Gated tool groups (e.g. the workspace): when the model calls a gateway tool, this
        method calls itself once with that group unlocked. The restarted request is a fresh
        conversation (system prompt + the user's request) that had the extra tools from the
        start, so the model never sees its tools change and does not drag along its earlier
        reasoning. Results of non-gateway tools it already got are carried over in the
        system prompt, and the round budget starts over. The gateway is not offered again.

        `history` is earlier exchanges from session memory (chat messages, may be empty). The
        groups in `unlocked` may also be opened up front, by a command such as /ws.
        """
        opts = self.config["model_options"]
        messages = [
            {"role": "system",
             "content": self._system_prompt(role, system_prompt, unlocked, note, gathered)},
            *history,
            {"role": "user", "content": self._user_content(user_text, images)}
        ]
        specs = self.tools.specs_for(role, unlocked)
        max_rounds = self.tools.max_rounds()
        gathered = list(gathered)
        for round_no in range(max_rounds + 1):
            offered = specs if (specs and round_no < max_rounds) else None
            message = self.client.chat_message(
                instance, messages, opts.get("temperature", 0.7), opts.get("max_tokens", 2048),
                tools=offered)
            calls = message.get("tool_calls") or []
            if not calls:
                return strip_thinking(message.get("content") or "")
            if round_no == max_rounds:  # Out of rounds and the model still wants tools.
                return strip_thinking(message.get("content") or "") or (
                    "(The model kept requesting tools and gave no answer. "
                    "Try raising 'Max tool rounds' in Settings.)")
            # Note: a call to a tool this role does not have is NOT executed; tools.run()
            # answers it with an error so the model can recover and answer normally.
            messages.append({"role": "assistant", "content": message.get("content") or "",
                             "tool_calls": calls})
            opened = None  # (group, note) when a gateway was called successfully this round.
            for call in calls:
                fn = call.get("function") or {}
                name, raw = fn.get("name", ""), fn.get("arguments")
                args = self._parse_tool_args(raw)
                status(self.tools.status_for(name, args))
                gate = self.tools.gateway_for(name, role)
                if gate is not None and gate.unlocks not in unlocked:
                    group, result = self.tools.unlock(name, args, role)
                    if group:
                        opened = opened or (group, result)
                        continue  # No tool message: this conversation is about to be replaced.
                elif gate is not None:
                    result = "Already open."
                else:
                    result = self.tools.run(name, args, role, unlocked)
                    if result.startswith("Error:"):
                        if not self._args_valid(raw):
                            result += BAD_ARGS_HINT
                    else:
                        gathered.append((name, args, result))
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                 "content": result})
            if opened:
                return self._completion(instance, role, system_prompt, user_text, images, status,
                                        unlocked | {opened[0]}, opened[1], gathered, history)
        return ""  # Unreachable: the final round always returns above.

    def _delegate(self, target, user_text, images=(), status=lambda message: None,
                  history=(), unlocked=frozenset(), note=""):
        # Swap models: unload Runner -> load target -> answer -> unload target -> reload
        # Runner. Shared by normal routing, the image shortcut and commands (see ask()).
        prompts = self.config["prompts"]
        routing = self.config["routing"]
        unload_runner = routing.get("unload_runner_during_delegation", True)
        restore_runner = routing.get("restore_runner_after_request", True)
        if unload_runner:
            self._unload("runner")
        try:
            instance = self._load(target)
            answer = self._completion(instance, target, prompts[f"{target}_system"], user_text,
                                      images, status, unlocked, note, history=history)
        except LMStudioError as exc:
            if images:
                raise LMStudioError(
                    f"{exc}\n\nThe image was sent to the {target.title()} model. "
                    f"Make sure it is a vision-capable model (with its vision/mmproj files)."
                ) from exc
            raise
        finally:
            # Cleanup must never mask the real error or discard a good answer. If the
            # runner fails to come back here, the next request simply loads it again.
            try:
                self._unload(target)
            except Exception:
                pass
            if unload_runner and restore_runner:
                try:
                    self._load("runner")
                except Exception:
                    pass
        return Reply(answer, target)

    # ---- session memory / commands -----------------------------------------

    def _history(self, router=False):
        """Remembered exchanges as chat messages ([] while memory is off). The router sees
        them in its own format, otherwise a small Runner copies the plain-text pattern of
        past answers and stops returning JSON."""
        if not self.memory.enabled:
            return []
        if not router:
            return self.memory.messages()
        return self.memory.messages(
            user_fmt=lambda text: "User request:\n" + text,
            assistant_fmt=lambda text: json.dumps({"action": "answer", "response": text},
                                                  ensure_ascii=False))

    def _open_groups(self, groups, role):
        """Open tool groups on the user's behalf. Returns (unlocked groups, system note)."""
        opened, notes = set(), []
        for group in groups:
            gate = self.tools.gateway_named_for(group)
            if gate is None or not self.tools.allowed(role, gate.name):
                name = gate.name if gate else group
                raise CommandError(f"'{group}' is turned off for {role.title()}. "
                                   f"Tick {name} → {role.title()} under Tools in Settings.")
            result, note = self.tools.open_group(group, role)
            if not result:
                raise CommandError(note.removeprefix("Error: "))
            opened.add(result)
            notes.append(note)
        return frozenset(opened), "\n\n".join(notes)

    @staticmethod
    def _command_notice(opts):
        """Status-line text for a prompt that held only commands (no request)."""
        wiped = " (history cleared)" if opts.forget else ""
        if opts.memory is False:
            text = "Session memory off" + wiped
        elif opts.memory:
            text = "Session memory on" + wiped
        else:
            text = "Memory cleared"
        return Reply(text, "", notice=True)

    def _remember(self, prompt, images, reply):
        if not self.memory.enabled:
            return
        user = prompt or (DEFAULT_IMAGE_PROMPT if images else "")
        if images:  # Only a marker: image data never goes into memory.
            user += f" [{len(images)} image{'s' if len(images) > 1 else ''} attached]"
        self.memory.add(user, reply.text)

    # ---- public API ------------------------------------------------------

    def ask(self, user_text, images=(), status_callback=lambda message: None):
        images = list(images or [])
        with self._lock:
            prompt, opts = self.commands.parse(user_text)
            if not prompt and not images:
                if opts.require_prompt:
                    raise CommandError(f"Type your request after {opts.require_prompt}, "
                                       f"for example: {opts.require_prompt} list my files")
                # Commands only: apply them and answer on the status line, no model involved.
                if opts.forget:
                    self.memory.clear()
                if opts.memory is not None:
                    self.memory.enabled = opts.memory
                return self._command_notice(opts)

            # Which model? Images need Deep; otherwise a command may choose; otherwise None
            # lets Runner route. Opening a tool group needs a known model, so it implies Basic.
            role = VISION_ROLE if images else (opts.role or ("basic" if opts.unlock else None))
            unlocked, note = self._open_groups(opts.unlock, role) if opts.unlock else (frozenset(), "")

            # Everything that can be refused has been checked: now apply the memory commands.
            if opts.forget:
                self.memory.clear()
            if opts.memory is not None:
                self.memory.enabled = opts.memory
            tags = tuple(opts.tags) + (("memory",) if self.memory.enabled else ())
            history = self._history()

            if role:
                if images:
                    # Images: skip the router entirely: only Deep can see images.
                    status_callback(f"Image attached · sending to {VISION_ROLE.title()}…")
                else:
                    label = " + ".join(opts.tags).capitalize() or "Command"
                    status_callback(f"{label} · sending to {role.title()}…")
                reply = self._delegate(role, prompt, images, status_callback, history, unlocked, note)
            else:
                reply = self._route(prompt, status_callback, history)
            reply.tags = tags
            self._remember(prompt, images, reply)
            return reply

    def _route(self, user_text, status_callback, history):
        """Normal path: Runner answers itself or hands the request to Basic / Deep."""
        runner = self._load("runner")
        prompts = self.config["prompts"]
        if not self.config["routing"].get("enabled", True):
            return Reply(self._completion(runner, "runner", prompts["runner_system"], user_text,
                                          status=status_callback, history=history), "runner")

        router_input = (
            "User request:\n" + user_text +
            "\n\nFollow the routing instructions exactly. Return the required JSON."
        )
        # Runner may use tools here too if config.json allows it (tools -> access).
        # Runner's persona (runner_system) comes first, then the routing instructions.
        # (Bug fix: runner_system used to be skipped whenever routing was enabled.)
        router_system = f"{prompts['runner_system']}\n\n{prompts['router']}"
        hints = self._router_hints()  # Added in code so existing config.json prompts keep working.
        if hints:
            router_system += f"\n{hints}"
        raw = self._completion(runner, "runner", router_system, router_input,
                               status=status_callback, history=self._history(router=True))
        decision = self._extract_json(raw)

        if not isinstance(decision, dict) or decision.get("action") != "delegate":
            if isinstance(decision, dict) and decision.get("action") == "answer":
                return Reply(str(decision.get("response", "")), "runner")
            return Reply(raw, "runner")

        target = str(decision.get("target", "basic")).lower()
        if target not in ("basic", "deep"):
            target = "basic"
        status_callback(str(decision.get("thinking") or f"Thinking with {target.title()}…"))
        return self._delegate(target, user_text, status=status_callback, history=history)
