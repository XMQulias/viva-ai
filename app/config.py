from __future__ import annotations
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"

# Neutral starting prompts. Edit them in Settings (stored in your own, git-ignored config.json).
# runner_system / shared_system are left empty on purpose: put a name or tone rules there.
ROUTER_PROMPT = (
    "You are the routing layer of a local assistant. Decide whether to answer the user's "
    "request yourself or hand it to a stronger model.\n"
    "- Answer it yourself: greetings, simple questions, short factual replies, quick rewrites.\n"
    "- Delegate to \"basic\": explanations, summaries, simple research, moderate reasoning.\n"
    "- Delegate to \"deep\": heavy research, difficult reasoning, coding, or anything involving images.\n"
    "Do not delegate just because a request is long. Be concise and do not overthink.\n"
    "Reply with ONLY valid JSON in one of these two forms:\n"
    "{\"action\":\"answer\",\"response\":\"your answer\"}\n"
    "{\"action\":\"delegate\",\"target\":\"basic\" or \"deep\",\"thinking\":\"a short user-facing status message\"}"
)
BASIC_PROMPT = ("You are the Basic model of a local assistant. Handle general questions, explanations, "
                "summaries and moderate reasoning. Be clear and practical.")
DEEP_PROMPT = ("You are the Deep model of a local assistant. Handle difficult reasoning, coding, "
               "image-based requests and complex research. Be thorough and explain important trade-offs.")

DEFAULTS = {
    "lm_studio": {"base_url": "http://localhost:1234", "api_token": "", "timeout_seconds": 300},
    "models": {"runner": "", "basic": "", "deep": ""},
    "model_options": {"context_length": 8192, "temperature": 0.7, "max_tokens": 2048, "flash_attention": True},
    "routing": {"enabled": True, "unload_runner_during_delegation": True, "restore_runner_after_request": True},
    "prompts": {"shared_system": "", "runner_system": "", "router": ROUTER_PROMPT,
                "basic_system": BASIC_PROMPT, "deep_system": DEEP_PROMPT},
    # access: {tool: {role: bool}}; settings: {tool: {key: value}}. Anything missing falls
    # back to each tool's own defaults (see app/tools/).
    "tools": {"max_rounds": 4, "max_result_chars": 4000, "access": {}, "settings": {}},
    # Prompt commands (/ws, /mem, ...). Only your overrides are stored here: {name: {key: text}};
    # defaults live with each command in app/commands.py.
    "commands": {},
    # Session memory: recent exchanges kept in RAM until the app closes (see app/memory.py).
    "memory": {"default_on": False, "max_turns": 10, "max_chars": 6000},
    # Updates: packages dropped in this folder are installed at startup (see app/updater.py).
    "updates": {"enabled": True, "folder": "updates", "keep_backups": 5,
                "on_modified": "overwrite", "verify_import": True, "protect": ""},
    # Text-to-speech (Kokoro, in-process). Paths are relative to the project folder.
    "tts": {
        "enabled": False, "auto_speak": True, "stop_on_close": True,
        "voice": "af_heart", "speed": 1.0, "volume": 1.0, "lang": "auto", "player": "auto",
        "model_path": "models/kokoro/kokoro-v1.0.onnx",
        "voices_path": "models/kokoro/voices-v1.0.bin"
    },
    "ui": {"always_on_top": True, "theme": "black", "accent": "#0000FF"}
}

def _merge(base, incoming):
    result = dict(base)
    for key, value in (incoming or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result

def load_config():
    if not CONFIG_PATH.exists():
        save_config(DEFAULTS)
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read config.json: {exc}") from exc
    return _merge(DEFAULTS, data)

def save_config(data):
    CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
