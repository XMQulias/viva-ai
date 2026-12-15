"""The reminder service: a tiny background loop that fires reminders and scheduled tasks on time.

It is started by the assistant (config.json -> reminders -> start_with_app) and keeps running
after the assistant closes, so reminders still appear. It loads no model and no Tk: it only wakes
up when something is due and then starts a short-lived helper process:
  reminder due   -> python -m app.reminder_window --ids N     shows the message, plays the recording
  task due       -> python -m app.reminder_window --task N    countdown (Esc cancels), then wakes the app

Command line:   python3 -m app.daemon [--status | --stop | --once]
In the assistant:  /reminders off  stops it and keeps it off;  /reminders on  starts it again.

It exits by itself when the assistant is updated (the next assistant start launches the new code),
when it is switched off, or on SIGTERM.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

import threading

from . import reminders, telegram
from .config import ROOT, load_config
from .updater import read_version

VERSION_CHECK_EVERY = 30.0  # seconds
MIN_SLEEP = 0.5


class Daemon:
    def __init__(self, root: Path = ROOT, config_loader=load_config, now=time.time, notify=telegram.send_text):
        self.root, self.load_config, self.now, self.notify = root, config_loader, now, notify
        self.children: list = []   # Helper processes; reaped each tick so none stays a zombie.
        self.threads: list = []    # Telegram sends (network, so never on the tick's own thread).

    def _telegram(self, config, folder, items):
        """Send fired reminders to Telegram as well as the screen (setting: reminders.telegram_notify)."""
        if not int(reminders.settings(config)["telegram_notify"]):
            return
        text = "\n\n".join(
            f"⏰ {i.get('title') or 'Reminder'}\n"
            + (f"(missed: was due {reminders.describe(i['due'])})\n" if i["late_s"] > 120 else "")
            + i["message"] for i in items)

        def send():
            try:
                reminders.log(folder, f"telegram: reminder sent to {self.notify(config, text)} user(s)")
            except Exception as exc:  # noqa: BLE001 - a network problem must not touch the service
                reminders.log(folder, f"telegram: could not send reminder ({exc})")
        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        self.threads = [t for t in self.threads if t.is_alive()] + [thread]

    def _spawn(self, module_args, folder):
        self.children.append(reminders.spawn(module_args, self.root, folder / "log.txt"))

    def tick(self) -> float:
        """Do whatever is due. Returns how many seconds to sleep before the next look."""
        config = self.load_config()
        poll = max(1.0, float(reminders.settings(config)["poll_seconds"]))
        folder = reminders.folder_of(config, self.root)
        store = reminders.Store(folder)
        self.children = [c for c in self.children if c.poll() is None]
        now = self.now()
        store.expire_stuck(now)

        reminders.sweep(store, config, now)  # Long-overdue reminders are dropped, not fired.
        due = store.claim_due(now)
        shown = [i for i in due if i["kind"] == "reminder"]
        if shown:
            self._spawn(["app.reminder_window", "--ids", ",".join(str(i["id"]) for i in shown)], folder)
            reminders.log(folder, "fired reminders " + ", ".join(f"#{i['id']}" for i in shown))
            self._telegram(config, folder, shown)
        for task in (i for i in due if i["kind"] == "task"):
            reason = None
            if task["late_s"] > task.get("grace_s", 1800):
                reason = f"overdue by {int(task['late_s'] // 60)} min (the computer was off or busy)"
            elif store.started_today(now) >= task.get("max_per_day", 5):
                reason = "daily limit of scheduled tasks reached"
            if reason:
                store.set_status(task["id"], "dropped", note=reason)
                reminders.log(folder, f"dropped task #{task['id']}: {reason}")
            else:
                self._spawn(["app.reminder_window", "--task", str(task["id"])], folder)
                reminders.log(folder, f"task #{task['id']} due: asking for confirmation")

        upcoming = [i["due"] for i in store.pending()]
        return max(MIN_SLEEP, min(poll, min(upcoming) - self.now())) if upcoming else poll


def _status_text(root: Path, config: dict) -> str:
    folder = reminders.folder_of(config, root)
    info = reminders.daemon_info(folder)
    pending = len(reminders.Store(folder).pending())
    return (f"Reminder service: {reminders.service_text(folder)}"
            + (f" (pid {info.get('pid')}, version {info.get('version')})" if reminders.daemon_running(folder) else "")
            + f"\nPending: {pending}   Folder: {folder}")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    config = load_config()
    folder = reminders.folder_of(config)
    if "--status" in argv:
        print(_status_text(ROOT, config))
        return 0
    if "--stop" in argv:
        print("Stopped." if reminders.stop_daemon(folder) else "Could not stop it.")
        return 0
    if "--once" in argv:  # One look, then exit (handy for checking things by hand).
        daemon = Daemon()
        daemon.tick()
        for thread in daemon.threads:  # Let a Telegram send finish before exiting.
            thread.join(15)
        return 0

    folder.mkdir(parents=True, exist_ok=True)
    lock = open(folder / "daemon.lock", "a")
    if fcntl:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("The reminder service is already running.", file=sys.stderr)
            return 0
    if reminders.switched_off(folder):
        return 0
    version = read_version(ROOT)
    info_path = folder / "daemon.json"
    info_path.write_text(json.dumps({"pid": os.getpid(), "version": version, "started": time.time()}),
                         encoding="utf-8")
    stop = {"now": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.update(now=True))
    reminders.log(folder, f"service started (pid {os.getpid()}, version {version})")

    daemon, last_check = Daemon(), time.time()
    try:
        while not stop["now"]:
            try:
                sleep_for = daemon.tick()
                if time.time() - last_check > VERSION_CHECK_EVERY:
                    last_check = time.time()
                    if read_version(ROOT) != version or reminders.switched_off(folder):
                        break  # Updated or switched off: leave; the next assistant start relaunches us.
            except Exception as exc:  # noqa: BLE001 - one bad moment (e.g. mid-update) must not end the service
                reminders.log(folder, f"error (will retry): {exc}")
                sleep_for = 5.0
            deadline = time.time() + sleep_for
            while not stop["now"] and time.time() < deadline:
                time.sleep(min(0.5, max(0.0, deadline - time.time())))
    finally:
        reminders.log(folder, "service stopped")
        info_path.unlink(missing_ok=True)
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
