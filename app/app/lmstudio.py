from __future__ import annotations
import json
import urllib.request
import urllib.error

class LMStudioError(RuntimeError):
    pass

class LMStudio:
    def __init__(self, config):
        self.base = config["lm_studio"]["base_url"].rstrip("/")
        self.token = config["lm_studio"].get("api_token", "").strip()
        self.timeout = int(config["lm_studio"].get("timeout_seconds", 300))

    def _request(self, method, path, payload=None, timeout=None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LMStudioError(f"LM Studio returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LMStudioError(f"Cannot reach LM Studio at {self.base}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LMStudioError("LM Studio returned an invalid JSON response.") from exc

    def test_connection(self):
        return self._request("GET", "/api/v1/models", timeout=8)

    def load_model(self, model_id, context_length=8192, flash_attention=True):
        if not model_id or model_id.startswith("REPLACE_"):
            raise LMStudioError("Set a valid model ID in Settings before loading this role.")
        payload = {"model": model_id, "context_length": int(context_length)}
        if flash_attention is not None:
            payload["flash_attention"] = bool(flash_attention)
        result = self._request("POST", "/api/v1/models/load", payload)
        instance = result.get("instance_id") or result.get("model_instance_id")
        if not instance:
            raise LMStudioError(f"Model load response did not contain an instance ID: {result}")
        return instance

    def unload_model(self, instance_id):
        if instance_id:
            self._request("POST", "/api/v1/models/unload", {"instance_id": instance_id})

    def chat_message(self, model, messages, temperature=0.7, max_tokens=2048, tools=None):
        """Returns the full assistant message dict (may contain `tool_calls`)."""
        payload = {
            "model": model, "messages": messages,
            "temperature": float(temperature), "max_tokens": int(max_tokens),
            "stream": False
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        result = self._request("POST", "/v1/chat/completions", payload)
        try:
            return result["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LMStudioError(f"Unexpected chat completion response: {result}") from exc

    def chat(self, model, messages, temperature=0.7, max_tokens=2048):
        """Text-only convenience wrapper."""
        return self.chat_message(model, messages, temperature, max_tokens).get("content") or ""
