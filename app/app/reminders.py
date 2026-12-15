"""Reminders and scheduled tasks: the shared store, time parsing and service helpers.

Who does what:
  tools (app/tools/reminders.py, schedule_task.py)   a model adds / lists / cancels items
  the app (app/ui.py)                                starts the service, runs activated tasks
  the service (app/daemon.py)                        wakes at each due time; stdlib only, no model, no Tk
  reminder windows (app/reminder_window.py)          a short-lived process that shows a due reminder

All of them share ONE store: <folder>/store.json (folder = config.json -> reminders.folder), updated
under a file lock with atomic writes. This module is stdlib-only so the service stays tiny.

Items:  kind "reminder" (a message shown, optionally with pre-recorded speech) or "task" (a prompt the
assistant runs by itself: self-activation). Status flow:
  reminder:  pending -> done            (a repeating reminder stays pending with its next due time)
  task:      pending -> confirming -> activated -> running -> done | failed
  any:       cancelled | dropped        (dropped = overdue beyond the grace period, limit hit, ...)
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl  # Linux/macOS: file locks. Without it the store still works, just unlocked.
except ImportError:  # pragma: no cover
    fcntl = None

from .config import DEFAULTS, ROOT, load_config
from .updater import read_version

ACCEPTED_TIMES = ("Use 'in 30 minutes', 'in 2h', '15:30', '3pm', 'tomorrow 09:00', "
                  "'monday 14:30' or '2026-12-13 15:00'.")
UNITS = {"s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
         "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
         "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
         "d": 86400, "day": 86400, "days": 86400, "w": 604800, "week": 604800, "weeks": 604800}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DEFAULT_HOUR = 9           # "tomorrow" or "monday" without a time means 09:00.
KEEP_FINISHED_S = 7 * 86400  # Finished items are forgotten after a week.
ACTIVE = ("pending", "confirming", "activated", "running")


# ---- settings and locations --------------------------------------------------------------

def settings(config: dict) -> dict:
    return {**DEFAULTS["reminders"], **(config.get("reminders") or {})}


def folder_of(config: dict, root: Path = ROOT) -> Path:
    folder = Path(str(settings(config)["folder"]).strip() or "reminders").expanduser()
    return folder if folder.is_absolute() else root / folder


def current_config() -> dict:
    return load_config()  # A function so tests can substitute a config.


def open_store(root: Path = ROOT) -> "Store":
    """The store, after dropping stale reminders so nothing dead is ever listed to a model."""
    config = current_config()
    store = Store(folder_of(config, root))
    sweep(store, config)
    return store


def sweep(store: "Store", config: dict, now: float | None = None) -> int:
    """Drop reminders that are overdue beyond reminders.expire_after_min (0 = never)."""
    try:
        limit = float(settings(config).get("expire_after_min", 0)) * 60
    except (TypeError, ValueError):
        return 0
    if limit <= 0 or not store.path.exists():
        return 0
    return store.drop_stale(now or time.time(), limit)


def log(folder: Path, text: str):
    with contextlib.suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "log.txt", "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")


# ---- time parsing: models name a time, code does the date math -----------------------------

def parse_duration(text: str):
    """'30 minutes', '2h', '1 hour 30 min', 'in 5m' -> seconds, or None if it is not a duration."""
    s = text.lower().strip().lstrip("+").strip()
    s = re.sub(r"^in\s+", "", s)
    token = r"\d+(?:\.\d+)?\s*[a-z]+"
    if not re.fullmatch(rf"{token}(?:\s*(?:,|and)?\s*{token})*", s):
        return None
    total = 0.0
    for number, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", s):
        if unit not in UNITS:
            return None
        total += float(number) * UNITS[unit]
    return total


def _clock(text: str):
    """'15:30', '3pm', '3:30 pm', '9' -> (hour, minute), or None."""
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text.strip())
    if not match:
        return None
    hour, minute, ampm = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    return (hour, minute) if hour < 24 and minute < 60 else None


def parse_when(text: str, now: dt.datetime) -> dt.datetime:
    """A time a model (or person) wrote -> local datetime. Raises ValueError with the accepted
    forms. `now` is passed in so it can be tested."""
    s = " ".join(str(text).lower().replace(",", " ").split())
    if not s:
        raise ValueError(ACCEPTED_TIMES)
    seconds = parse_duration(s)
    if seconds is not None:
        return now + dt.timedelta(seconds=seconds)
    iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ t]+(\d{1,2}):(\d{2})(?::\d{2})?)?", s)
    if iso:
        year, month, day, hour, minute = iso.groups()
        try:
            return dt.datetime(int(year), int(month), int(day), int(hour or DEFAULT_HOUR), int(minute or 0))
        except ValueError:
            raise ValueError(f"'{text}' is not a real date and time. {ACCEPTED_TIMES}")
    match = re.fullmatch(r"(today|tomorrow|(?:next\s+)?(?:" + "|".join(WEEKDAYS) + r"))?\s*(?:at\s+)?(.*)", s)
    if match:
        day_word, rest = match.group(1), match.group(2)
        clock = _clock(rest) if rest else None
        if rest and clock is None:
            raise ValueError(f"I could not understand the time '{text}'. {ACCEPTED_TIMES}")
        hour, minute = clock or (DEFAULT_HOUR, 0)
        if day_word is None:  # A bare clock time: the next time it occurs.
            when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            return when if when > now else when + dt.timedelta(days=1)
        base = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if day_word == "today":
            if base <= now:
                raise ValueError(f"That time today has already passed. It is now {describe(now.timestamp())}.")
            return base
        if day_word == "tomorrow":
            return base + dt.timedelta(days=1)
        target = WEEKDAYS.index(day_word.split()[-1])
        ahead = (target - now.weekday()) % 7
        if day_word.startswith("next"):
            ahead = ahead or 7
        when = base + dt.timedelta(days=ahead)
        return when if when > now else when + dt.timedelta(days=7)
    raise ValueError(f"I could not understand the time '{text}'. {ACCEPTED_TIMES}")


def describe(ts: float, now: dt.datetime | None = None) -> str:
    """'Sat 12 Dec 15:05' (with the year when it is not the current one)."""
    when = dt.datetime.fromtimestamp(ts)
    year = (now or dt.datetime.now()).year
    return when.strftime("%a %d %b %Y %H:%M" if when.year != year else "%a %d %b %H:%M")


def next_occurrence(due: float, repeat: str, after: float) -> float:
    """The first repeat of `due` that lies after `after` (daily / weekdays / weekly), keeping the
    same wall-clock time across daylight-saving changes."""
    when = dt.datetime.fromtimestamp(due)
    for _ in range(100000):
        when += dt.timedelta(days=7 if repeat == "weekly" else 1)
        if repeat == "weekdays" and when.weekday() >= 5:
            continue
        if when.timestamp() > after:
            break
    return when.timestamp()


# ---- the store ---------------------------------------------------------------------------

class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = self.folder / "store.json"

    @staticmethod
    def _empty() -> dict:
        return {"version": 1, "next_id": 1, "items": [], "last_fired": None}

    def read(self) -> dict:
        """The current data without locking (writes are atomic renames, so this is safe)."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty()
        return {**self._empty(), **data}

    @contextlib.contextmanager
    def transaction(self):
        """Read-modify-write under a lock. Leaving the block normally saves; an exception does not."""
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / "store.lock", "a") as lock:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)
            data = self.read()
            yield data
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, self.path)

    # -- queries
    def items(self, kind: str | None = None, status: str | None = None) -> list:
        return [i for i in self.read()["items"]
                if (kind is None or i["kind"] == kind) and (status is None or i["status"] == status)]

    def pending(self, kind: str | None = None) -> list:
        return sorted(self.items(kind, "pending"), key=lambda i: i["due"])

    def get(self, item_id: int):
        return next((i for i in self.read()["items"] if i["id"] == item_id), None)

    def started_today(self, now: float) -> int:
        """Scheduled tasks that were allowed to start today (for the daily limit)."""
        today = dt.date.fromtimestamp(now)
        return sum(1 for i in self.items("task") if i.get("activated_at")
                   and dt.date.fromtimestamp(i["activated_at"]) == today)

    # -- changes
    def add(self, **fields) -> dict:
        with self.transaction() as data:
            item = {"id": data["next_id"], "status": "pending", "created": time.time(), **fields}
            data["next_id"] += 1
            data["items"].append(item)
            return dict(item)

    def update(self, item_id: int, **fields) -> bool:
        with self.transaction() as data:
            for item in data["items"]:
                if item["id"] == item_id:
                    item.update(fields)
                    return True
        return False

    def set_status(self, item_id: int, status: str, **extra) -> bool:
        if status not in ACTIVE:
            extra.setdefault("finished", time.time())
        return self.update(item_id, status=status, **extra)

    def cancel(self, item_id: int):
        """Cancel a waiting item. Returns it, or None if there is nothing to cancel."""
        with self.transaction() as data:
            for item in data["items"]:
                if item["id"] == item_id and item["status"] in ("pending", "activated"):
                    item.update(status="cancelled", finished=time.time())
                    self._forget_audio(item)
                    return dict(item)
        return None

    def claim_due(self, now: float) -> list:
        """Mark everything that is due as fired and return copies (with `late_s`).
        Reminders are done (or move to their next repeat); tasks start their confirmation."""
        fired = []
        with self.transaction() as data:
            for item in data["items"]:
                if item["status"] != "pending" or item["due"] > now:
                    continue
                copy = dict(item, late_s=now - item["due"])
                if item["kind"] == "task":
                    item.update(status="confirming", confirming_at=now)
                else:
                    data["last_fired"] = item["id"]
                    item.update(fired=now, fired_due=item["due"])
                    if item.get("repeat"):
                        item["due"] = next_occurrence(item["due"], item["repeat"], now)
                    else:
                        item.update(status="done", finished=now)
                fired.append(copy)
            self._prune(data, now)
        return fired

    def drop_stale(self, now: float, max_late_s: float) -> int:
        """Reminders overdue by more than `max_late_s` were missed (service off, computer asleep):
        a one-off is marked dropped so it no longer looks active; a repeating one skips ahead."""
        count = 0
        with self.transaction() as data:
            for item in data["items"]:
                if item["kind"] != "reminder" or item["status"] != "pending" or item["due"] > now - max_late_s:
                    continue
                if item.get("repeat"):
                    item["due"] = next_occurrence(item["due"], item["repeat"], now)
                else:
                    item.update(status="dropped", finished=now, note="missed: overdue and never shown")
                    self._forget_audio(item)
                count += 1
        return count

    def claim_activated(self):
        """The app takes one approved task to run (atomic: two apps never run the same one)."""
        with self.transaction() as data:
            for item in data["items"]:
                if item["kind"] == "task" and item["status"] == "activated":
                    item.update(status="running", started=time.time())
                    return dict(item)
        return None

    def expire_stuck(self, now: float) -> int:
        """Tasks whose confirmation window or run was lost (crash) must not linger forever."""
        count = 0
        with self.transaction() as data:
            for item in data["items"]:
                if item["status"] == "confirming" and now - item.get("confirming_at", now) > 600:
                    item.update(status="dropped", finished=now, note="confirmation window was lost")
                elif item["status"] == "running" and now - item.get("started", now) > 6 * 3600:
                    item.update(status="failed", finished=now, note="the run never finished")
                else:
                    continue
                count += 1
        return count

    def _forget_audio(self, item: dict):
        if item.get("audio"):
            with contextlib.suppress(OSError):
                (self.folder / item["audio"]).unlink()

    def _prune(self, data: dict, now: float):
        keep = []
        for item in data["items"]:
            if item["status"] in ACTIVE or now - item.get("finished", now) < KEEP_FINISHED_S:
                keep.append(item)
            else:
                self._forget_audio(item)
        data["items"] = keep


# ---- pre-recorded speech -----------------------------------------------------------------

_renderer = None


def set_renderer(function):
    """The app registers fn(text, wav_path, on_done) which records speech in the background."""
    global _renderer
    _renderer = function


def request_audio(store: Store, item: dict):
    """Pre-record `item`'s message if speech is available (the app has registered a renderer)."""
    if _renderer is None:
        return
    relative = f"audio/{item['id']}.wav"

    def finished(ok: bool):
        if ok:
            store.update(item["id"], audio=relative)

    _renderer(item["message"], str(store.folder / relative), finished)


# ---- the background service and the app's heartbeat ----------------------------------------

def spawn_detached(module_args: list, root: Path, log_path: Path):
    """Start `python -m <module_args>` fully detached: it keeps running after the app closes."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as out:
        return subprocess.Popen([sys.executable, "-m", *module_args], cwd=root, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)


spawn = spawn_detached  # Looked up at call time, so tests can replace it.


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def daemon_info(folder: Path) -> dict:
    try:
        return json.loads((folder / "daemon.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def daemon_running(folder: Path) -> bool:
    """True if a service holds its lock (the lock vanishes with the process, even after a crash)."""
    lock_path = folder / "daemon.lock"
    if not lock_path.exists():
        return False
    if fcntl is None:  # pragma: no cover
        return _pid_alive(daemon_info(folder).get("pid"))
    with open(lock_path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
    return False


def stop_daemon(folder: Path, wait: float = 3.0) -> bool:
    pid = daemon_info(folder).get("pid")
    if not (pid and _pid_alive(pid)):
        return not daemon_running(folder)
    with contextlib.suppress(OSError):
        os.kill(int(pid), signal.SIGTERM)
    deadline = time.time() + wait
    while time.time() < deadline and daemon_running(folder):
        time.sleep(0.1)
    return not daemon_running(folder)


def switched_off(folder: Path) -> bool:
    """The user typed /reminders off: stay off until /reminders on (even across app restarts)."""
    return (folder / "daemon.off").exists()


def set_switched_off(folder: Path, off: bool):
    folder.mkdir(parents=True, exist_ok=True)
    flag = folder / "daemon.off"
    if off:
        flag.write_text("switched off with /reminders off\n", encoding="utf-8")
    else:
        flag.unlink(missing_ok=True)


def ensure_daemon(config: dict, root: Path = ROOT) -> str:
    """Make sure the service runs. Returns 'off', 'running' or 'started'. A service that is
    running OLD code (the app was updated) is replaced."""
    folder = folder_of(config, root)
    if switched_off(folder):
        return "off"
    if daemon_running(folder):
        if daemon_info(folder).get("version") == read_version(root):
            return "running"
        stop_daemon(folder)
    spawn(["app.daemon"], root, folder / "daemon.log")
    return "started"


def heartbeat(folder: Path, now: float | None = None):
    """The app calls this every few seconds so the service can tell whether it is open."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "app.alive").write_text(str(now or time.time()), encoding="utf-8")


def app_alive(folder: Path, now: float | None = None, max_age: float = 20.0) -> bool:
    try:
        return (now or time.time()) - float((folder / "app.alive").read_text()) < max_age
    except (OSError, ValueError):
        return False


def ensure_app(config: dict, root: Path = ROOT) -> bool:
    """Open the assistant if it is not running (so it can carry out an approved task)."""
    folder = folder_of(config, root)
    if app_alive(folder) or not settings(config)["launch_app_for_tasks"]:
        return False
    spawn(["app.main"], root, folder / "app.log")
    return True


# ---- text for lists and commands ---------------------------------------------------------

def service_text(folder: Path) -> str:
    if switched_off(folder):
        return "switched off (type /reminders on)"
    return "running" if daemon_running(folder) else "not running (starts with the assistant)"


def list_text(store: Store, now: float | None = None) -> str:
    """Pending reminders and tasks, one per line, with the ids needed to cancel them."""
    now = now or time.time()
    lines = []
    for item in store.pending():
        extra = f", repeats {item['repeat']}" if item.get("repeat") else ""
        if item["due"] < now - 60:  # Past due yet still waiting: the service is not running.
            extra += ", OVERDUE (service not running)"
        if item["kind"] == "task":
            flag = " [from web content]" if item.get("tainted") else ""
            lines.append(f"#{item['id']}  {describe(item['due'])}  TASK for {item.get('model', 'basic')}: "
                         f"{item['prompt'][:80]}  (set by {item.get('created_by', '?')}{flag})")
        else:
            lines.append(f"#{item['id']}  {describe(item['due'])}  {item['message'][:80]}{extra}")
    return "\n".join(lines) or "(nothing scheduled)"


# Words after /reminders that it handles itself; any other text is a request to set a reminder.
LOCAL_WORDS = ("", "list", "status", "on", "off")


@dataclass
class LocalResult:
    text: str
    window: str = ""  # If set, show `text` in a window with this title (otherwise the status bar).


def local_action(name: str, arg: str, config: dict, root: Path = ROOT, now: float | None = None) -> LocalResult:
    """What /reminders, /cancel and /snooze do (no model involved)."""
    now = now or time.time()
    folder = folder_of(config, root)
    store = Store(folder)
    arg = arg.strip()
    if name == "reminders":
        word = arg.lower()
        if word == "off":
            set_switched_off(folder, True)
            stop_daemon(folder)
            return LocalResult("Reminder service switched off. Nothing will fire until you type /reminders on.")
        if word == "on":
            set_switched_off(folder, False)
            return LocalResult(f"Reminder service {ensure_daemon(config, root)}.")
        if word not in ("", "list", "status"):
            return LocalResult("Use /reminders, /reminders off or /reminders on.")
        sweep(store, config, now)  # Never list reminders that are long dead.
        header = f"Reminder service: {service_text(folder)}\nNow: {describe(now)}\n\n"
        return LocalResult(header + list_text(store, now), window="Reminders")
    if name == "cancel":
        try:
            item_id = int(arg.lstrip("#"))
        except ValueError:
            return LocalResult("Use /cancel <number>, e.g. /cancel 3 (numbers are shown by /reminders).")
        item = store.cancel(item_id)
        return LocalResult(f"Cancelled #{item_id}." if item else f"Nothing waiting with number {item_id}.")
    if name == "snooze":
        minutes = float(settings(config)["snooze_minutes"])
        if arg:
            seconds = parse_duration(arg + ("m" if arg.replace(".", "", 1).isdigit() else ""))
            if seconds is None:
                return LocalResult("Use /snooze, /snooze 10m or /snooze 1h.")
        else:
            seconds = minutes * 60
        last = store.get(store.read()["last_fired"]) if store.read()["last_fired"] else None
        if last is None:
            return LocalResult("Nothing to snooze yet.")
        store.add(kind="reminder", due=now + seconds, title=last.get("title", "Reminder"),
                  message=last["message"], audio=last.get("audio", ""), created_by=last.get("created_by", "user"))
        return LocalResult(f"Snoozed '{last['message'][:40]}' until {describe(now + seconds)}.")
    return LocalResult(f"Unknown action {name}.")
