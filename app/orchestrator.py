from __future__ import annotations
import datetime
import json
import re
import threading
from dataclasses import dataclass
from .lmstudio import LMStudio, LMStudioError
from .tools import ToolRegistry

# Only Deep is vision-capable, so any request carrying images goes straight to it.
VISION_ROLE = "deep"
DEFAULT_IMAGE_PROMPT = "Describe the attached image."


@dataclass
class Reply:
    text: str
    model: str  # Role that produced the answer: runner / basic / deep.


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
    def __init__(self, config, client=None, tools=None):
        self.config = config
        self.client = client or LMStudio(config)
        self.tools = tools or ToolRegistry(config)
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

    def _system_prompt(self, role, system_prompt):
        """Build the final system prompt: shared prompt + role prompt, plus a short tool note (and today's date, which models don't know) when this
        role has tools, so it knows when to reach for them."""
        # Optional prompts.shared_system goes to every model (name, tone, language rules).
        shared = self.config["prompts"].get("shared_system", "").strip()
        if shared:
            system_prompt = f"{shared}\n\n{system_prompt}"
        names = [t.name for t in self.tools.for_role(role)]
        if not names:
            return system_prompt
        return (f"{system_prompt}\n\nToday's date is {datetime.date.today().isoformat()}. "
                f"You can call these tools: {', '.join(names)}. Use them only when you need "
                f"current or external information; answer directly otherwise.")

    @staticmethod
    def _parse_tool_args(raw):
        if isinstance(raw, dict):
            return raw
        try:
            args = json.loads(raw or "{}")
            return args if isinstance(args, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _completion(self, instance, role, system_prompt, user_text, images=(),
                    status=lambda message: None):
        """One model answer, including any tool calls it makes along the way.

        Loop: ask the model -> if it requests tools, run them, add the results to the
        conversation and ask again. After `max_rounds` tool rounds the model is asked once
        more WITHOUT tools so it must answer with what it has.
        """
        opts = self.config["model_options"]
        messages = [
            {"role": "system", "content": self._system_prompt(role, system_prompt)},
            {"role": "user", "content": self._user_content(user_text, images)}
        ]
        specs = self.tools.specs_for(role)
        max_rounds = self.tools.max_rounds()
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
            for call in calls:
                fn = call.get("function") or {}
                name, args = fn.get("name", ""), self._parse_tool_args(fn.get("arguments"))
                status(self.tools.status_for(name, args))
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                 "content": self.tools.run(name, args, role)})
        return ""  # Unreachable: the final round always returns above.

    def _delegate(self, target, user_text, images=(), status=lambda message: None):
        # Swap models: unload Runner -> load target -> answer -> unload target -> reload
        # Runner. Shared by normal routing and the image shortcut in ask().
        prompts = self.config["prompts"]
        routing = self.config["routing"]
        unload_runner = routing.get("unload_runner_during_delegation", True)
        restore_runner = routing.get("restore_runner_after_request", True)
        if unload_runner:
            self._unload("runner")
        try:
            instance = self._load(target)
            answer = self._completion(instance, target, prompts[f"{target}_system"], user_text,
                                      images, status)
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

    # ---- public API ------------------------------------------------------

    def ask(self, user_text, images=(), status_callback=lambda message: None):
        images = list(images or [])
        with self._lock:
            if images:
                # Images: skip the router entirely: only Deep can see images.
                status_callback(f"Image attached · sending to {VISION_ROLE.title()}…")
                return self._delegate(VISION_ROLE, user_text, images, status_callback)

            runner = self._load("runner")
            prompts = self.config["prompts"]
            if not self.config["routing"].get("enabled", True):
                return Reply(self._completion(runner, "runner", prompts["runner_system"], user_text,
                                          status=status_callback), "runner")

            router_input = (
                "User request:\n" + user_text +
                "\n\nFollow the routing instructions exactly. Return the required JSON."
            )
            # Runner may use tools here too if config.json allows it (tools -> access).
            # Runner's persona (runner_system) comes first, then the routing instructions.
            # (Bug fix: runner_system used to be skipped whenever routing was enabled.)
            router_system = f"{prompts['runner_system']}\n\n{prompts['router']}"
            raw = self._completion(runner, "runner", router_system, router_input,
                                   status=status_callback)
            decision = self._extract_json(raw)

            if not isinstance(decision, dict) or decision.get("action") != "delegate":
                if isinstance(decision, dict) and decision.get("action") == "answer":
                    return Reply(str(decision.get("response", "")), "runner")
                return Reply(raw, "runner")

            target = str(decision.get("target", "basic")).lower()
            if target not in ("basic", "deep"):
                target = "basic"
            status_callback(str(decision.get("thinking") or f"Thinking with {target.title()}…"))
            return self._delegate(target, user_text, status=status_callback)
