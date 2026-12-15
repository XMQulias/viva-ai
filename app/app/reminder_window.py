"""A short-lived process started by the reminder service (app/daemon.py).

    python -m app.reminder_window --ids 3,4    show those reminders, one window each, a pause apart,
                                               playing the pre-recorded speech as each one opens
    python -m app.reminder_window --task 5     scheduled task: a countdown window ("Esc cancels");
                                               when it runs out the task is approved and the assistant
                                               is woken up (started if it is not running)

Windows use the same bare look and one-by-one queue as the windows the AI opens (app/viewer.py).
The process ends when the last window is closed and the audio has finished.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time

from . import reminders
from .config import load_config
from .presenter import WindowSpec
from .theme import BG, BORDER, FG


def _popup(win, focus=True):
    """Always on top and (optionally) focused. The hidden root window is not made a parent, so
    nothing here depends on it being visible."""
    def apply():
        if win.winfo_exists():
            win.attributes("-topmost", True)
            win.lift()
            if focus:
                win.focus_force()
    apply()
    win.after(60, apply)
    win.after(250, apply)


def _late_note(item: dict) -> str:
    late = item.get("fired", 0) - item.get("fired_due", 0)
    if late > 120:  # The computer was off or asleep: say so instead of pretending it is on time.
        return f"(missed: was due {reminders.describe(item['fired_due'])})\n\n"
    return ""


def show_reminders(ids: list, config: dict, store: reminders.Store):
    import tkinter as tk
    from tkinter import font as tkfont
    from .tts import find_player
    from .viewer import WindowManager

    cfg = reminders.settings(config)
    root = tk.Tk()
    root.withdraw()
    font = tkfont.nametofont("TkFixedFont").copy()
    font.configure(size=13)
    player = find_player(config.get("tts", {}).get("player", "auto")) if cfg["play_audio"] else None
    audio = []  # Playback processes, so the process waits for the speech to finish.

    def on_open(spec, _win):
        path = spec.options.get("audio")
        if player and path:
            audio.append(subprocess.Popen(player + [path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    manager = WindowManager(root, {"bg": BG, "fg": FG, "border": BORDER, "font": font}, _popup,
                            refocus=lambda: None, on_open=on_open)
    options = {"delay_ms": 1000, "max_open": 50, "auto_close_s": int(cfg["auto_close_s"]),
               "max_chars": 20000, "max_width_chars": 80, "max_height_lines": 30,
               "cascade_px": int(cfg["cascade_px"]),
               "wrap": 1, "reuse": 0, "take_focus": int(bool(cfg["take_focus"]))}
    for item_id in ids:
        item = store.get(item_id)
        if item is None:
            continue
        wav = store.folder / item["audio"] if item.get("audio") else None
        spec_options = dict(options, audio=str(wav) if wav and wav.exists() else "")
        manager.enqueue(WindowSpec("text", item.get("title") or "Reminder",
                                   _late_note(item) + item["message"], f"reminder:{item['id']}", spec_options))

    def finished():
        playing = [p for p in audio if p.poll() is None]
        if not manager.windows and not manager.queue.busy and not playing:
            root.quit()
        else:
            root.after(500, finished)

    root.after(1500, finished)
    root.mainloop()


def confirm_task(item: dict, seconds: int) -> bool:
    """The countdown window. True = let the task run, False = the user pressed Esc."""
    import tkinter as tk
    from tkinter import font as tkfont

    root = tk.Tk()
    root.withdraw()
    font = tkfont.nametofont("TkFixedFont").copy()
    font.configure(size=13)
    win = tk.Toplevel(root)
    win.withdraw()  # Built and placed while hidden, then shown (otherwise it can appear at 0,0 first).
    win.configure(bg=BG)
    win.title("Scheduled task")
    state = {"left": seconds, "go": False}

    def text():
        return (f"Scheduled task starts in {state['left']} s   ·   Esc cancels\n\n"
                f"{item['prompt'][:300]}\n\n"
                f"set by {item.get('created_by', '?')} on {reminders.describe(item['created'])}")

    label = tk.Label(win, text=text(), bg=BG, fg=FG, font=font, justify="left", anchor="w",
                     padx=18, pady=14, wraplength=620, highlightthickness=1,
                     highlightbackground=BORDER, highlightcolor=BORDER)
    label.pack()

    def tick():
        if not win.winfo_exists():
            return
        state["left"] -= 1
        if state["left"] <= 0:
            state["go"] = True
            win.destroy()
        else:
            label.config(text=text())
            win.after(1000, tick)

    win.bind("<Escape>", lambda _e: win.destroy())
    win.update_idletasks()
    win.geometry(f"+{(win.winfo_screenwidth() - win.winfo_reqwidth()) // 2}"
                 f"+{(win.winfo_screenheight() - win.winfo_reqheight()) // 3}")
    win.deiconify()
    _popup(win)
    win.after(1000, tick)
    win.wait_window()
    root.destroy()
    return state["go"]


def run_task(task_id: int, config: dict, store: reminders.Store):
    item = store.get(task_id)
    if item is None or item["status"] != "confirming":
        return
    seconds = max(0, int(item.get("confirm_s", 15)))
    go = confirm_task(item, seconds) if seconds else True
    if not go:
        store.set_status(task_id, "cancelled", note="cancelled at the countdown")
        reminders.log(store.folder, f"task #{task_id} cancelled by the user")
        return
    store.set_status(task_id, "activated", activated_at=time.time())
    reminders.log(store.folder, f"task #{task_id} approved")
    if reminders.ensure_app(config):
        reminders.log(store.folder, "assistant was not running: started it")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", default="")
    parser.add_argument("--task", type=int, default=0)
    args = parser.parse_args(argv)
    config = load_config()
    store = reminders.Store(reminders.folder_of(config))
    if args.task:
        run_task(args.task, config, store)
    elif args.ids:
        show_reminders([int(i) for i in args.ids.split(",") if i.strip()], config, store)
    return 0


if __name__ == "__main__":
    sys.exit(main())
