"""Telegram remote interface using the Bot API and stdlib long polling.

The bot is an optional transport adapter: messages are passed to the existing Orchestrator,
so model routing, tools and session memory remain shared with the desktop assistant.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger(__name__)
MAX_MESSAGE = 4000


def send_text(config, text) -> int:
    """Send `text` to every allowed user without a running bot (used by the reminder service, which
    outlives the app). Returns how many users got it; 0 if Telegram is off or not configured."""
    bot = TelegramBot(config, None)
    sent = 0
    if not bot.enabled:
        return 0
    for user_id in sorted(bot.allowed_user_ids):
        try:
            bot._send(user_id, text)  # A private chat id equals the user's id.
            sent += 1
        except Exception:  # One unreachable user must not stop the others.
            LOG.exception("Telegram notification to %s failed", user_id)
    return sent


class TelegramBot:
    def __init__(self, config, orchestrator):
        settings = config.get("telegram") or {}
        self.token = str(settings.get("bot_token", "")).strip()
        raw_ids = settings.get("allowed_user_ids", [])
        if isinstance(raw_ids, str):
            raw_ids = raw_ids.split(",")
        self.allowed_user_ids = set()
        for value in raw_ids:
            try:
                self.allowed_user_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        self.orchestrator = orchestrator
        self.enabled = bool(settings.get("enabled")) and bool(self.token) and bool(self.allowed_user_ids)
        self._stop = threading.Event()
        self._thread = None
        self._offset = None
        self._messages = queue.Queue(maxsize=10)
        self.on_reply = None  # Optional fn(reply): called after each answer is sent (desktop speech).
        self._api = f"https://api.telegram.org/bot{self.token}"

    def start(self):
        """Start polling in a daemon thread. Returns False if not configured."""
        if not self.enabled:
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        worker = threading.Thread(target=self._work, name="telegram-worker", daemon=True)
        worker.start()
        self._thread = threading.Thread(target=self._poll, name="telegram-bot", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()

    def _request(self, method, payload=None, timeout=15):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self._api}/{method}", data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method="POST" if data else "GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
        if not result.get("ok"):
            raise RuntimeError(result.get("description") or "Telegram API request failed")
        return result.get("result")

    def _send(self, chat_id, text):
        text = str(text or "").strip() or "(No text response.)"
        # Telegram's message limit is 4096 characters. Leave room for safety.
        chunks = [text[i:i + MAX_MESSAGE] for i in range(0, len(text), MAX_MESSAGE)]
        for chunk in chunks:
            self._request("sendMessage", {"chat_id": chat_id, "text": chunk},
                          timeout=20)

    def _send_window(self, chat_id, kind, title, content):
        """Deliver show_window output as its own Telegram message/media item."""
        if kind == "text":
            self._send(chat_id, f"🪟 {title}\n\n{content}")
            return
        path = str(content)
        with open(path, "rb") as stream:
            payload = stream.read()
        filename = os.path.basename(path) or "attachment"
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        boundary = "----VivaAITelegramBoundary7MA4YWxkTrZu0gW"
        field = "photo" if mime.startswith("image/") and not filename.lower().endswith(".gif") else "document"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode(),
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
             f"filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n").encode(),
            payload,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        request = urllib.request.Request(
            f"{self._api}/{'sendPhoto' if field == 'photo' else 'sendDocument'}",
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
        if not result.get("ok"):
            raise RuntimeError(result.get("description") or "Telegram media upload failed")
        self._send(chat_id, f"🪟 Sent: {title}")

    def _handle(self, update):
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        sender = message.get("from") or {}
        user_id = sender.get("id")
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if (user_id not in self.allowed_user_ids or chat_id is None
                or chat.get("type") != "private"):
            return
        text = message.get("text") or message.get("caption") or ""
        if not text.strip():
            self._send(chat_id, "Please send a text message for now.")
            return

        command = text.strip().split(maxsplit=1)[0].split("@", 1)[0].lower()
        if command == "/start":
            self._send(chat_id, "VivaAI is connected. Send me a message to talk to your local assistant.\n"
                               "Use /help to see available commands.")
            return
        if command == "/help":
            self._send(chat_id, "Send a normal message to talk to VivaAI. Existing assistant commands "
                               "such as /ws, /remind, /reminders, /snooze and the workspace commands "
                               "(/list, /show, /write, /overwrite, /move, /remove) are also available.")
            return

        try:
            self._messages.put_nowait((chat_id, text))
        except queue.Full:
            self._send(chat_id, "I'm busy with queued requests. Please try again in a moment.")

    def _work(self):
        while not self._stop.is_set():
            try:
                chat_id, text = self._messages.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                reply = self.orchestrator.ask(
                    text, status_callback=lambda _status: None,
                    transport_context={"source": "telegram",
                                       "send_window": lambda kind, title, content:
                                           self._send_window(chat_id, kind, title, content)})
                self._send(chat_id, reply.text)
                if callable(self.on_reply):
                    self.on_reply(reply)
            except Exception:
                LOG.exception("Telegram request failed")
                try:
                    self._send(chat_id, "Sorry, the assistant couldn't complete that request. "
                                        "Check the desktop app log for details.")
                except Exception:
                    LOG.exception("Could not send Telegram error response")
            finally:
                self._messages.task_done()

    def _poll(self):
        # Long polling needs no public IP, webhook, port forwarding or inbound connection.
        while not self._stop.is_set():
            try:
                params = {"timeout": 25, "allowed_updates": ["message", "edited_message"]}
                if self._offset is not None:  # Omitted (not null) on the first poll.
                    params["offset"] = self._offset
                updates = self._request("getUpdates", params, timeout=35)
                for update in updates or []:
                    if self._stop.is_set():
                        break
                    self._offset = int(update.get("update_id", 0)) + 1
                    try:
                        self._handle(update)
                    except Exception:
                        LOG.exception("Could not process Telegram update")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError):
                if not self._stop.is_set():
                    LOG.exception("Telegram polling failed; retrying shortly")
                    self._stop.wait(5)
            except Exception:
                if not self._stop.is_set():
                    LOG.exception("Unexpected Telegram bot error; retrying shortly")
                    self._stop.wait(5)
