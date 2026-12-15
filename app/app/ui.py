"""Terminal-style popup window.

Layout of this file, top to bottom:
  1. constants / key definitions
  2. AssistantUI.__init__      - builds the widgets
  3. window / bindings         - keyboard handling, incl. the Right Alt + , hotkey
  4. status line + animation   - status text, blinking ">" prompt, busy spinner
  5. attachments               - clipboard image paste and the little [image] chips
  6. background work           - sending prompts without freezing the window
  7. response window           - where answers are shown
  8. settings window           - hidden; opened only by the hotkey
  9. close()                   - unloads models before exiting
"""
from __future__ import annotations
import datetime
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox

from . import __app_name__, __version__, clipboard, presenter, reminders
from .attachments import ImageAttachment
from .commands import CommandError
from .config import DEFAULTS, save_config
from .lmstudio import LMStudio
from .orchestrator import Orchestrator, VISION_ROLE
from .tts import Speaker
from .viewer import WindowManager
from .tools import ROLES
from . import telegram
from .telegram import TelegramBot

from .theme import BG, FG, MUTED, DIM, BORDER, CHIP_BG, ERROR
SPINNER = "|/-\\"
MAX_IMAGES = 4        # Per prompt. Local vision models have small context windows.
MAX_INPUT_LINES = 8   # The input box grows with its text up to this many lines.

# Right Alt shows up as Alt_R on US layouts and as AltGr (ISO_Level3_Shift) on most
# European layouts; accept all of them.
RIGHT_ALT_KEYSYMS = {"Alt_R", "ISO_Level3_Shift", "Mode_switch"}
COMMA_KEYSYMS = {"comma", "less"}
X11_COMMA_KEYCODE = 59  # Physical comma key; keysym changes while AltGr is held.


def flat_button(parent, text, command, primary=False, font=None):
    return tk.Button(parent, text=text, command=command, bg=FG if primary else BG,
                     fg=BG if primary else FG, activebackground=MUTED if primary else FG,
                     activeforeground=BG, relief="flat", bd=0, highlightthickness=1,
                     highlightbackground=BORDER, padx=14, pady=3, font=font, cursor="hand2")


class AssistantUI:
    def __init__(self, root, config, notice=""):
        self.root, self.config = root, config
        self._notice = notice  # e.g. "Updated 0.0.8alpha → 0.0.9alpha"; shown once the app is ready.
        self.accent = config["ui"].get("accent", "#0000FF")
        self.topmost = bool(config["ui"].get("always_on_top", True))
        self.orchestrator = Orchestrator(config)
        self.telegram = TelegramBot(config, self.orchestrator)
        if self.telegram.start():
            print("[telegram] bot polling started", file=sys.stderr)

        self.attachments: list[ImageAttachment] = []
        self.busy = False
        self._closing = False
        self._ralt_down = False
        self._settings_win = None
        self._tick_n = 0
        self._flash_job = None
        self._idle_status = "Runner is starting…"
        # Tk is not thread-safe. Worker threads put results in this queue and the main
        # thread picks them up in _poll_events(); workers never call Tk themselves.
        self._events: queue.Queue = queue.Queue()
        # Text-to-speech (Kokoro, CPU, background threads). Its messages arrive through the
        # same event queue as everything else, so the speaker never touches Tk itself.
        self.speaker = Speaker(config, notify=lambda text: self._post("tts_note", text))
        self._speech_win = None  # Response window whose text is currently being read
        # Replies to Telegram prompts can also be read aloud here (setting tts.speak_telegram).
        self.telegram.on_reply = lambda reply: self._post("telegram_reply", reply)

        self.mono = tkfont.nametofont("TkFixedFont").copy()
        self.mono.configure(size=13)
        self.mono_bold = self.mono.copy()
        self.mono_bold.configure(weight="bold")
        self.small = tkfont.nametofont("TkDefaultFont").copy()
        self.small.configure(size=9)
        self.tiny = self.small.copy()
        self.tiny.configure(size=8)
        # Windows the AI opens (show_window tool). Tools run on a worker thread, so requests
        # arrive through the event queue and are opened here on the Tk thread, one at a time.
        self.windows = WindowManager(root, {"bg": BG, "fg": FG, "border": BORDER, "font": self.mono},
                                     popup=self._make_popup, refocus=self._refocus)
        presenter.set_handler(lambda spec: self._post("window", spec))
        # Reminders: speech is pre-recorded when a reminder is set; the background service is started
        # with the app (and keeps running after it closes); approved scheduled tasks are picked up here.
        reminders.set_renderer(self._record_reminder)
        threading.Thread(target=self._ensure_service, daemon=True).start()
        self.root.after(2000, self._tick_schedule)

        root.title(__app_name__)
        root.configure(bg=BG)
        root.resizable(False, False)
        root.attributes("-topmost", self.topmost)
        root.protocol("WM_DELETE_WINDOW", self.close)

        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(14, 8))

        # Attachment chips sit above the prompt box. This frame is only shown (packed)
        # while at least one image is attached; see _render_chips().
        self.chips = tk.Frame(body, bg=BG)

        # The prompt box: a bordered frame holding the ">" label and the text input.
        # (There is deliberately no title label and no Settings button; settings are
        # opened with Right Alt + , and that hint is shown in the footer.)
        self.box = tk.Frame(body, bg=BG, highlightthickness=1, highlightbackground=BORDER)
        self.box.pack(fill="x")
        self.prompt = tk.Label(self.box, text=">", bg=BG, fg=self.accent, font=self.mono_bold,
                               bd=0, padx=0, pady=0)
        self.prompt.pack(side="left", anchor="n", padx=(12, 8), pady=(9, 0))
        self.input = tk.Text(self.box, height=1, width=60, wrap="word", bg=BG, fg=FG,
                             insertbackground=FG, insertwidth=2, relief="flat", bd=0,
                             highlightthickness=0, font=self.mono, padx=0, pady=8, undo=True)
        # NOTE: accent is pure blue, which is hard to read on black. It is used for the ">"
        # prompt, spinner and focus border only; the caret and all readable text stay white.
        self.input.pack(side="left", fill="x", expand=True, padx=(0, 12))

        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x", pady=(8, 0))
        self.status = tk.Label(foot, text=self._idle_status, bg=BG, fg=MUTED, font=self.small,
                               anchor="w")
        self.status.pack(fill="x")
        tk.Label(foot, text="Enter send  ·  Shift+Enter newline  ·  Ctrl+V paste image  ·  "
                            "Right Alt+, settings  ·  Esc quit",
                 bg=BG, fg=DIM, font=self.tiny, anchor="w").pack(fill="x", pady=(2, 0))

        self._bind_input()
        self.input.focus_set()
        # Re-apply always-on-top once the window is actually mapped (see _make_popup).
        root.after(100, lambda: root.attributes("-topmost", self.topmost))
        self._center()
        self._poll_events()
        self._tick()
        threading.Thread(target=self._startup, daemon=True).start()

    # ---- window / bindings ------------------------------------------------

    def _center(self):
        self.root.update_idletasks()
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        x = (self.root.winfo_screenwidth() - w) // 2
        y = max(40, self.root.winfo_screenheight() // 4)
        self.root.geometry(f"+{x}+{y}")

    def _make_popup(self, win, focus=True):
        """Make a window behave like a pop-up: always on top, shown immediately, focused.

        Setting -topmost once is not reliable on every window manager (KDE/KWin can ignore
        it when set before the window is mapped, and may refuse to focus new windows), so
        the hints are applied now AND re-applied a moment after the window appears.
        """
        def apply():
            if not win.winfo_exists():
                return
            win.attributes("-topmost", True)
            win.lift()
            if focus:
                win.focus_force()
        win.attributes("-topmost", True)
        win.transient(self.root)  # Tells the WM this belongs to the assistant: keep it above.
        apply()
        win.after(60, apply)
        win.after(250, apply)

    def _bind_input(self):
        inp = self.input
        inp.bind("<Return>", self.submit)
        inp.bind("<KP_Enter>", self.submit)
        inp.bind("<Shift-Return>", self._newline)
        inp.bind("<BackSpace>", self._backspace)
        inp.bind("<<Paste>>", self._on_paste)
        for seq in ("<Control-Shift-V>", "<Control-Shift-v>"):
            inp.bind(seq, self._on_paste_image)
        inp.bind("<Control-a>", self._select_all)
        inp.bind("<KeyRelease>", self._fit_input)
        inp.bind("<FocusIn>", lambda _e: self.box.config(highlightbackground=self.accent))
        inp.bind("<FocusOut>", lambda _e: self.box.config(highlightbackground=BORDER))
        # Instance-level so the hotkey is seen before Text's own key handling can insert
        # a character; bind_all covers the case where focus is in another app window.
        inp.bind("<KeyPress>", self._on_key_press)
        self.root.bind_all("<KeyPress>", self._on_key_press, add="+")
        self.root.bind_all("<KeyRelease>", self._on_key_release, add="+")
        self.root.bind_all("<FocusOut>", lambda _e: setattr(self, "_ralt_down", False), add="+")
        self.root.bind("<Escape>", self._escape)
        self.root.bind_all("<Control-period>", self._stop_speech)  # Works from any window

    def _on_key_press(self, event):
        """Detects Right Alt + comma.

        Tk cannot tell Left Alt from Right Alt in a key's modifier state, so instead we
        remember whether the Right Alt key itself is currently held (_ralt_down) and
        check that flag when the comma key arrives.
        """
        if event.keysym in RIGHT_ALT_KEYSYMS:
            self._ralt_down = True
            return None
        if self._ralt_down and (
            event.keysym in COMMA_KEYSYMS
            or (self._is_x11() and event.keycode == X11_COMMA_KEYCODE)
        ):
            self.open_settings()
            return "break"
        return None

    def _on_key_release(self, event):
        if event.keysym in RIGHT_ALT_KEYSYMS:
            self._ralt_down = False

    def _is_x11(self):
        try:
            return self.root.tk.call("tk", "windowingsystem") == "x11"
        except tk.TclError:
            return False

    def _escape(self, _event=None):
        # Esc priority: 1) stop speech, 2) clear typed text/attachments, 3) quit.
        if self.speaker.is_speaking():
            self._stop_speech()
            return
        if self.input.get("1.0", "end-1c") or self.attachments:
            self.input.delete("1.0", "end")
            self.attachments.clear()
            self._render_chips()
            self._fit_input()
            self.flash("Cleared · press Esc again to quit")
        else:
            self.close()

    def _stop_speech(self, _event=None):
        self.speaker.stop()
        return "break"

    def _on_tts_note(self, text):
        self.flash(text, 7000)

    def _select_all(self, _event=None):
        self.input.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _newline(self, _event=None):
        self.input.insert("insert", "\n")
        self._fit_input()
        return "break"

    def _backspace(self, _event=None):
        # Terminal-style: backspace on an empty prompt removes the last attachment.
        if self.attachments and not self.input.get("1.0", "end-1c"):
            self.attachments.pop()
            self._render_chips()
            return "break"
        return None

    def _fit_input(self, _event=None):
        # Grow/shrink the input box (1..MAX_INPUT_LINES) to fit the text, counting
        # wrapped lines too. The window resizes itself to match.
        result = self.input.count("1.0", "end-1c", "displaylines")
        lines = result[0] if isinstance(result, tuple) and result else (result or 1)
        lines = max(1, min(MAX_INPUT_LINES, int(lines)))
        if int(self.input.cget("height")) != lines:
            self.input.config(height=lines)

    # ---- status line ------------------------------------------------------

    def flash(self, text, ms=3500):
        if self._flash_job:
            self.root.after_cancel(self._flash_job)
        self.status.config(text=text[:110])
        self._flash_job = self.root.after(ms, self._restore_status)

    def _idle_line(self):
        """Idle status text, with the session-memory state appended while memory is on."""
        memory = self.orchestrator.memory.status_text()
        return (self._idle_status + (f"  ·  {memory}" if memory else ""))[:110]

    def _restore_status(self):
        self._flash_job = None
        if self._closing:
            return
        if self.busy:
            self.status.config(text="Working…")
        else:
            self.status.config(text=self._attachment_status() or self._idle_line())

    def _attachment_status(self):
        n = len(self.attachments)
        if not n:
            return ""
        noun = "image" if n == 1 else "images"
        return f"{n} {noun} attached · will be sent to {VISION_ROLE.title()}"

    # ---- animation: blinking prompt / busy spinner ------------------------

    def _tick(self):
        if self._closing:
            return
        self._tick_n += 1
        if self.busy:
            self.prompt.config(text=SPINNER[self._tick_n % len(SPINNER)], fg=self.accent)
        else:
            typing = bool(self.input.get("1.0", "end-1c"))
            visible = typing or (self._tick_n // 5) % 2 == 0  # ~0.55 s blink when idle
            self.prompt.config(text=">", fg=self.accent if visible else BG)
        self.root.after(110, self._tick)

    # ---- attachments ------------------------------------------------------

    def _clipboard_text(self):
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return ""

    def _on_paste(self, _event=None):
        # Ctrl+V. Text on the clipboard wins (returning None lets Tk paste it as usual);
        # only if there is no text do we look for an image. Tk itself cannot read images,
        # so clipboard.read_image() shells out to xclip / wl-paste.
        if self._clipboard_text():
            return None  # Plain text: let Tk paste it normally.
        self.attach_from_clipboard()
        return "break"

    def _on_paste_image(self, _event=None):
        # Ctrl+Shift+V: prefer the image even if the clipboard also carries text
        # (some apps put a text rendering next to the image they copy).
        self.attach_from_clipboard()
        return "break"

    def attach_from_clipboard(self):
        # If this app owns the clipboard (e.g. after "Copy answer"), it only holds text,
        # and asking ourselves for an image would freeze the window until a timeout.
        try:
            if self.root.selection_own_get(selection="CLIPBOARD") is not None:
                self.flash("Nothing to paste: the clipboard has no image")
                return
        except tk.TclError:
            pass
        if len(self.attachments) >= MAX_IMAGES:
            self.flash(f"At most {MAX_IMAGES} images per prompt")
            return
        try:
            image = clipboard.read_image()
        except (clipboard.ClipboardUnavailable, clipboard.ClipboardImageTooLarge) as exc:
            self.flash(str(exc), 7000)
            return
        if image is None:
            self.flash("Nothing to paste: the clipboard has no text or image")
            return
        self.attachments.append(image)
        self._render_chips()

    def _remove_attachment(self, index):
        if 0 <= index < len(self.attachments):
            del self.attachments[index]
            self._render_chips()
        self.input.focus_set()

    def _render_chips(self):
        # Rebuild the "[image 1 · 1280x720 · 212 KB ×]" chips. Click a chip (or press
        # Backspace on an empty prompt) to remove an image.
        for child in self.chips.winfo_children():
            child.destroy()
        if not self.attachments:
            self.chips.pack_forget()
        else:
            if not self.chips.winfo_ismapped():
                self.chips.pack(fill="x", before=self.box, pady=(0, 8))
            for i, image in enumerate(self.attachments):
                chip = tk.Label(self.chips, text=f"[image {i + 1} · {image.describe()}  ×]",
                                bg=CHIP_BG, fg=FG, font=self.small, padx=6, pady=3,
                                cursor="hand2")
                chip.pack(side="left", padx=(0, 6))
                chip.bind("<Button-1>", lambda _e, idx=i: self._remove_attachment(idx))
                chip.bind("<Enter>", lambda _e, c=chip: c.config(fg=ERROR))
                chip.bind("<Leave>", lambda _e, c=chip: c.config(fg=FG))
        if not self.busy:
            self.status.config(text=self._attachment_status() or self._idle_line())

    # ---- background work --------------------------------------------------

    def _post(self, kind, payload=None):
        self._events.put((kind, payload))

    def _poll_events(self):
        if self._closing:
            return
        try:
            while True:
                kind, payload = self._events.get_nowait()
                getattr(self, f"_on_{kind}")(payload)
        except queue.Empty:
            pass
        self.root.after(60, self._poll_events)

    def _startup(self):
        try:
            self.orchestrator.startup()
            text = "Ready · Runner loaded"
        except Exception as exc:
            text = "Startup error: " + str(exc)
        if self._notice:
            text += f"  ·  {self._notice}"
        self._post("ready", text.replace("\n", " "))

    def _on_ready(self, text):
        self._idle_status = text
        if not self.busy:
            self.status.config(text=self._attachment_status() or self._idle_line())

    def _on_window(self, spec):
        self.windows.enqueue(spec)

    # ---- reminders and scheduled tasks (see app/reminders.py) ---------------------------

    def _record_reminder(self, text, path, done):
        """Pre-record a reminder's speech in the background (only if speech is enabled)."""
        if self.speaker.settings()["enabled"]:
            threading.Thread(target=lambda: done(self.speaker.render(text, path)), daemon=True).start()

    def _ensure_service(self):
        try:
            if reminders.settings(self.config)["start_with_app"]:
                reminders.ensure_daemon(self.config)
        except Exception as exc:  # noqa: BLE001 - reminders must never stop the assistant
            print(f"[reminders] could not start the service: {exc}", file=sys.stderr)

    def _tick_schedule(self):
        """Every few seconds: tell the service the assistant is open, and run an approved task
        if nothing else is going on (a task waits until the current request is finished)."""
        if self._closing:
            return
        try:
            folder = reminders.folder_of(self.config)
            reminders.heartbeat(folder)
            if not self.busy:
                task = reminders.Store(folder).claim_activated()
                if task:
                    self._start_scheduled(task)
        except Exception as exc:  # noqa: BLE001
            print(f"[reminders] {exc}", file=sys.stderr)
        poll = max(1.0, float(reminders.settings(self.config)["poll_seconds"]))
        self.root.after(int(poll * 1000), self._tick_schedule)

    def _start_scheduled(self, task):
        self.busy = True
        self.status.config(text=f"Scheduled task: {task.get('title', '')[:60]}…")
        threading.Thread(target=self._scheduled_worker, args=(task,), daemon=True).start()

    def _scheduled_worker(self, task):
        store = reminders.Store(reminders.folder_of(self.config))
        label = f"⏰ {task.get('title') or 'Scheduled task'}"
        try:
            reply = self.orchestrator.run_scheduled(
                task, status_callback=lambda msg: self._post("status", msg))
            store.set_status(task["id"], "done", result=reply.text[:1000])
            self._post("answer", (label, [], reply))
            self._telegram_task(label, reply.text)
        except CommandError as exc:  # A safeguard stopped it: cancelled, not failed.
            store.set_status(task["id"], "cancelled", note=str(exc))
            self._post("error", (label, [], str(exc)))
            self._telegram_task(label, f"Task cancelled: {exc}")
        except Exception as exc:  # noqa: BLE001
            store.set_status(task["id"], "failed", note=str(exc)[:300])
            self._post("error", (label, [], str(exc)))
            self._telegram_task(label, f"Task failed: {exc}")

    def _telegram_task(self, label, text):
        """Send a scheduled task's outcome to Telegram too (setting reminders.telegram_task_output).
        Runs on the task's worker thread; send_text never raises."""
        if reminders.settings(self.config)["telegram_task_output"]:
            telegram.send_text(self.config, f"{label}\n\n{text}")

    def _on_status(self, text):
        if self.busy:
            self.status.config(text=text[:110])

    def submit(self, _event=None):
        # Enter pressed. The prompt and any attached images are sent together; the
        # orchestrator forwards them to the Deep model when images are present.
        # Only one request at a time: models are loaded/unloaded in place.
        if self.busy:
            self.flash("Still working on the previous request…")
            return "break"
        prompt = self.input.get("1.0", "end-1c").strip()
        images = list(self.attachments)
        if not prompt and not images:
            return "break"
        self.input.delete("1.0", "end")
        self.attachments.clear()
        self._fit_input()
        self.busy = True
        self._render_chips()
        self.status.config(text="Working…")
        threading.Thread(target=self._ask_worker, args=(prompt, images), daemon=True).start()
        return "break"

    def _ask_worker(self, prompt, images):
        # Runs on a background thread (LM Studio calls can take minutes).
        try:
            reply = self.orchestrator.ask(
                prompt, images, status_callback=lambda msg: self._post("status", msg))
            self._post("answer", (prompt, images, reply))
        except Exception as exc:
            self._post("error", (prompt, images, str(exc)))

    def _finish(self):
        self.busy = False
        self._idle_status = "Ready"
        self.status.config(text=self._attachment_status() or self._idle_line())

    def _on_answer(self, payload):
        prompt, images, reply = payload
        self._finish()
        if reply.notice:  # Only commands were typed (e.g. /mem): no model, no window.
            self.flash(reply.text)
            return
        self.show_response(prompt, images, reply.text, model=reply.model, tags=reply.tags)
        if self.speaker.settings()["auto_speak"]:
            self._speak(reply.text, self._latest_response)  # No-op unless TTS is enabled

    def _on_telegram_reply(self, reply):
        """A Telegram prompt was answered: read it aloud on this computer if that is switched on."""
        settings = self.speaker.settings()
        if settings["enabled"] and settings["speak_telegram"] and not reply.notice and reply.text:
            self._speak(reply.text, None)

    def _on_error(self, payload):
        prompt, images, message = payload
        self._finish()
        self.status.config(text="Request failed")
        self.show_response(prompt, images, message, error=True)

    # ---- response window --------------------------------------------------

    def show_response(self, prompt, images, text, model=None, error=False, tags=()):
        win = tk.Toplevel(self.root)
        self._latest_response = win
        win.title(f"{__app_name__} response")
        win.configure(bg=BG)
        win.geometry("760x500")

        foot = tk.Frame(win, bg=BG)
        foot.pack(side="bottom", fill="x", padx=14, pady=(0, 12))
        hint = "Esc close  ·  Ctrl+C copy selection"
        if self.speaker.enabled and not error:
            hint += "  ·  Ctrl+S read aloud / stop  ·  Ctrl+. stop"
        tk.Label(foot, text=hint, bg=BG, fg=DIM, font=self.tiny).pack(side="left")
        flat_button(foot, "Close", win.destroy, font=self.small).pack(side="right")
        copy_btn = flat_button(foot, "Copy answer", lambda: self._copy(text, copy_btn),
                               font=self.small)
        copy_btn.pack(side="right", padx=(0, 8))

        frame = tk.Frame(win, bg=BG, highlightthickness=1, highlightbackground=BORDER)
        frame.pack(fill="both", expand=True, padx=14, pady=14)
        scroll = tk.Scrollbar(frame, bg=BG, troughcolor=BG, activebackground=BORDER, bd=0,
                              highlightthickness=0, relief="flat", width=10)
        box = tk.Text(frame, wrap="word", bg=BG, fg=FG, insertbackground=FG, relief="flat", bd=0,
                      highlightthickness=0, font=self.mono, padx=12, pady=10,
                      yscrollcommand=scroll.set, selectbackground=BORDER)
        scroll.config(command=box.yview)
        scroll.pack(side="right", fill="y")
        box.pack(side="left", fill="both", expand=True)

        box.tag_config("arrow", foreground=self.accent, font=self.mono_bold)
        box.tag_config("prompt", foreground=FG, font=self.mono_bold)
        box.tag_config("muted", foreground=MUTED, font=self.small)
        box.tag_config("error", foreground=ERROR)
        box.insert("end", "> ", "arrow")
        box.insert("end", (prompt or "(image only)") + "\n", "prompt")
        for i, image in enumerate(images):
            box.insert("end", f"  [image {i + 1} · {image.describe()}]\n", "muted")
        if model:
            box.insert("end", f"  via {model.title()}" + "".join(f" · {t}" for t in tags) + "\n", "muted")
        box.insert("end", "\n")
        box.insert("end", text, "error" if error else "")
        box.config(state="disabled")

        def copy_selection(_e=None):
            try:
                selected = box.get("sel.first", "sel.last")
            except tk.TclError:
                selected = text
            self._copy(selected)
            return "break"

        for seq in ("<Control-c>", "<Control-C>", "<Control-Shift-C>"):
            box.bind(seq, copy_selection)
        box.bind("<Control-a>", lambda _e: (box.tag_add("sel", "1.0", "end-1c"), "break")[1])
        box.bind("<Button-1>", lambda _e: box.focus_set())
        win.bind("<Escape>", lambda _e: win.destroy())
        if not error:  # Ctrl+S: read this answer aloud, or stop if it is being read.
            win.bind("<Control-s>", lambda _e: self._toggle_speech(text, win))
        win.bind("<Destroy>", lambda e: e.widget is win and self._on_response_closed(win))
        self._make_popup(win)  # Response is a pop-up, like the main window.

    def _speak(self, text, win):
        if self.speaker.speak(text):
            self._speech_win = win

    def _toggle_speech(self, text, win):
        if self.speaker.is_speaking():
            self.speaker.stop()
        elif not self.speaker.enabled:
            self.flash("Text-to-speech is off: enable it in Settings (Right Alt + ,)")
        else:
            self._speak(text, win)
        return "break"

    def _on_response_closed(self, win):
        # Closing the window that is being read stops the voice (optional, see Settings).
        # A newer reply's speech is left alone.
        if self._speech_win is win:
            self._speech_win = None
            if self.speaker.settings()["stop_on_close"]:
                self.speaker.stop()
        self._refocus()

    def _copy(self, text, button=None):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        if button is not None:
            button.config(text="Copied")
            self.root.after(1200, lambda: button.winfo_exists() and button.config(text="Copy answer"))

    def _refocus(self):
        if not self._closing:
            self.root.after(50, lambda: self.input.focus_force())

    # ---- settings (opened with Right Alt + ,) -----------------------------

    def open_settings(self):
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.deiconify()
            self._settings_win.lift()
            self._settings_win.focus_force()
            return
        self._settings_win = self._build_settings()

    def _build_settings(self):
        win = tk.Toplevel(self.root)
        win.title(f"{__app_name__} settings")
        win.configure(bg=BG)
        win.geometry("680x700")
        canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
        scrollbar = tk.Scrollbar(win, command=canvas.yview, bg=BG, troughcolor=BG,
                                 activebackground=BORDER, bd=0, highlightthickness=0, width=10)
        inner = tk.Frame(canvas, bg=BG)
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window_id, width=e.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def wheel(event):
            if event.num == 4 or getattr(event, "delta", 0) > 0:
                canvas.yview_scroll(-3, "units")
            elif event.num == 5 or getattr(event, "delta", 0) < 0:
                canvas.yview_scroll(3, "units")
        for seq in ("<Button-4>", "<Button-5>", "<MouseWheel>"):
            win.bind(seq, wheel)
        win.bind("<Escape>", lambda _e: win.destroy())
        win.bind("<Destroy>", lambda e: e.widget is win and self._refocus())

        fields = {}

        def section(title):
            tk.Label(inner, text=title, bg=BG, fg=FG,
                     font=self.mono_bold).pack(anchor="w", padx=16, pady=(14, 5))

        def field(label, key, value, multiline=False, height=5, secret=False):
            tk.Label(inner, text=label, bg=BG, fg=MUTED,
                     font=self.small).pack(anchor="w", padx=16, pady=(5, 2))
            if multiline:
                widget = tk.Text(inner, height=height, bg=BG, fg=FG, insertbackground=FG,
                                 relief="flat", highlightthickness=1, highlightbackground=BORDER,
                                 highlightcolor=self.accent, wrap="word", font=self.small,
                                 selectbackground=BORDER)
                widget.pack(fill="x", padx=16)
                widget.insert("1.0", value)
            else:
                widget = tk.Entry(inner, bg=BG, fg=FG, insertbackground=FG, relief="flat",
                                  highlightthickness=1, highlightbackground=BORDER,
                                  highlightcolor=self.accent, font=self.small,
                                  show="*" if secret else "")
                widget.pack(fill="x", padx=16, ipady=5)
                widget.insert(0, str(value))
            fields[key] = widget

        tk.Label(inner, text=f"{__app_name__} {__version__}  ·  Right Alt + , to open settings  ·  Esc to close", bg=BG,
                 fg=DIM, font=self.tiny).pack(anchor="w", padx=16, pady=(12, 0))
        section("LM Studio")
        field("Server URL", "url", self.config["lm_studio"]["base_url"])
        field("API token (optional)", "token", self.config["lm_studio"].get("api_token", ""))
        section("Model IDs: use IDs shown by LM Studio")
        for role in ("runner", "basic", "deep"):
            label = role.title() + ("  (must be vision-capable: receives pasted images)"
                                    if role == VISION_ROLE else "")
            field(label, role, self.config["models"].get(role, ""))
        section("Generation")
        field("Context length", "context", self.config["model_options"]["context_length"])
        field("Temperature", "temperature", self.config["model_options"]["temperature"])
        field("Maximum output tokens", "max_tokens", self.config["model_options"]["max_tokens"])
        # ---- Tools: generated from the registry, so new files in app/tools/ appear here
        # automatically. Changes apply immediately (no restart needed).
        registry = self.orchestrator.tools
        section("Tools: which model may use which tool")
        field("Max tool rounds per answer", "tool_rounds", self.config["tools"].get("max_rounds", 4))
        access_vars = {}
        for tool in registry.configurable():
            tk.Label(inner, text=f"{tool.name}: {tool.description}", bg=BG, fg=FG, font=self.small,
                     wraplength=600, justify="left").pack(anchor="w", padx=16, pady=(12, 2))
            row = tk.Frame(inner, bg=BG)
            row.pack(anchor="w", padx=16)
            for role in ROLES:
                var = tk.BooleanVar(value=registry.allowed(role, tool.name))
                access_vars[(tool.name, role)] = var
                tk.Checkbutton(row, text=role.title(), variable=var, bg=BG, fg=FG,
                               selectcolor="#222222", activebackground=BG, activeforeground=FG,
                               highlightthickness=0, bd=0, font=self.small).pack(side="left", padx=(0, 14))
            current = registry.settings_for(tool)
            for key in tool.defaults:
                hint = tool.setting_help.get(key)
                field(f"{tool.name}: {key}" + (f"  ({hint})" if hint else ""),
                      f"tool:{tool.name}:{key}", current[key])
        # ---- Session memory (RAM only, cleared when the app closes). Limits apply at once;
        # the "on at startup" box is read when the app starts.
        memory = self.orchestrator.memory
        mem_cfg = memory.settings()
        commands = self.orchestrator.commands
        mem_trigger = commands.trigger_for("mem") or "/mem"
        section("Session memory")
        mem_default = tk.BooleanVar(value=bool(mem_cfg["default_on"]))
        tk.Checkbutton(inner, text=f"Start every session with memory on (otherwise type {mem_trigger})",
                       variable=mem_default, bg=BG, fg=FG, selectcolor="#222222",
                       activebackground=BG, activeforeground=FG, highlightthickness=0, bd=0,
                       font=self.small).pack(anchor="w", padx=16)
        field("Most exchanges remembered (oldest are dropped first)", "mem_turns", mem_cfg["max_turns"])
        field("Most characters remembered (about 4 per token; keep well below the context length)",
              "mem_chars", mem_cfg["max_chars"])
        # ---- Commands: generated from the registry, so a new command class appears here too.
        section("Commands: typed at the start of a prompt, can be combined (e.g. /ws /mem ...)")
        for command in commands.commands:
            tk.Label(inner, text=f"{command.name}: {command.description}", bg=BG, fg=FG,
                     font=self.small, wraplength=600, justify="left").pack(anchor="w", padx=16, pady=(12, 2))
            current = commands.settings_for(command)
            for key in command.defaults:
                hint = command.setting_help.get(key)
                field(f"{command.name}: {key}" + (f"  ({hint})" if hint else ""),
                      f"cmd:{command.name}:{key}", current[key])
        # ---- Clock and reminders (app/clock.py, app/reminders.py).
        def checkbox(text, value):
            var = tk.BooleanVar(value=bool(value))
            tk.Checkbutton(inner, text=text, variable=var, bg=BG, fg=FG, selectcolor="#222222",
                           activebackground=BG, activeforeground=FG, highlightthickness=0, bd=0,
                           font=self.small).pack(anchor="w", padx=16)
            return var

        # ---- Telegram remote interface. The bot starts only after restart with these settings.
        tg_cfg = {**DEFAULTS["telegram"], **self.config.get("telegram", {})}
        section("Telegram (remote access to this local assistant)")
        telegram_on = checkbox("Enable Telegram bot (restart required)", tg_cfg["enabled"])
        field("Bot token from @BotFather", "telegram_token", tg_cfg["bot_token"], secret=True)
        allowed_ids = tg_cfg.get("allowed_user_ids", [])
        if not isinstance(allowed_ids, str):
            allowed_ids = ", ".join(str(value) for value in allowed_ids)
        field("Allowed Telegram user IDs (comma-separated; get yours from @userinfobot)", 
              "telegram_users", allowed_ids)
        tk.Label(inner, text="Only these user IDs can use the assistant. Keep the bot token private. "
                             "Telegram messages pass through Telegram's servers.",
                 bg=BG, fg=DIM, font=self.tiny, wraplength=600, justify="left").pack(
                     anchor="w", padx=16, pady=(3, 0))

        clock_cfg = {**DEFAULTS["clock"], **self.config.get("clock", {})}
        section("Clock (every model is told the current date and time)")
        clock_on = checkbox("Tell every model the current date and time", clock_cfg["enabled"])
        clock_tz = checkbox("Include the time zone offset, e.g. (UTC+01:00)", clock_cfg["show_timezone"])
        field("Format (Python strftime codes)", "clock_format", clock_cfg["format"])
        section("Windows")
        field("Live windows (/reminders, /list, /show) refresh themselves every this many ms (0 = never)",
              "live_ms", {**DEFAULTS["ui"], **self.config.get("ui", {})}["live_refresh_ms"])
        rem_cfg = reminders.settings(self.config)
        section("Reminders and scheduled tasks (background service; type /reminders off to stop it)")
        rem_start = checkbox("Start the reminder service whenever the assistant starts", rem_cfg["start_with_app"])
        rem_audio = checkbox("Play pre-recorded speech when a reminder appears (needs speech enabled)", rem_cfg["play_audio"])
        rem_focus = checkbox("Reminder windows take keyboard focus (so Esc closes them)", rem_cfg["take_focus"])
        rem_tg = checkbox("Also send fired reminders to Telegram (needs the Telegram bot enabled below)", rem_cfg["telegram_notify"])
        rem_tg_task = checkbox("Also send scheduled task output to Telegram", rem_cfg["telegram_task_output"])
        rem_launch = checkbox("Start the assistant by itself to run an approved scheduled task", rem_cfg["launch_app_for_tasks"])
        field("Reminders folder (relative to the project, or absolute)", "rem_folder", rem_cfg["folder"])
        field("How often the service checks for changes, in seconds", "rem_poll", rem_cfg["poll_seconds"])
        field("Close reminder windows after this many seconds (0 = never)", "rem_close", rem_cfg["auto_close_s"])
        field("Offset between reminder windows shown together, in pixels", "rem_cascade", rem_cfg["cascade_px"])
        field("Default /snooze pause, in minutes", "rem_snooze", rem_cfg["snooze_minutes"])
        field("Drop reminders that are overdue by more than this many minutes (0 = never)", "rem_expire", rem_cfg["expire_after_min"])
        # ---- Updates: packages in this folder are installed when the app starts (app/updater.py).
        upd_cfg = {**DEFAULTS["updates"], **self.config.get("updates", {})}
        section("Updates (installed at startup from a folder; applies at the next start)")
        upd_on = tk.BooleanVar(value=bool(upd_cfg["enabled"]))
        upd_verify = tk.BooleanVar(value=bool(upd_cfg["verify_import"]))
        for var, text in ((upd_on, "Install update packages found in the folder when the app starts"),
                          (upd_verify, "After installing, test-start the app and undo the update if it fails")):
            tk.Checkbutton(inner, text=text, variable=var, bg=BG, fg=FG, selectcolor="#222222",
                           activebackground=BG, activeforeground=FG, highlightthickness=0, bd=0,
                           font=self.small).pack(anchor="w", padx=16)
        field("Updates folder (relative to the project, or absolute)", "upd_folder", upd_cfg["folder"])
        field("Backups to keep (one per installed update)", "upd_backups", upd_cfg["keep_backups"])
        field("If a file was edited locally: overwrite (backup kept) or skip (refuse the update)",
              "upd_modified", upd_cfg["on_modified"])
        field("Extra protected paths the updater may never touch (comma-separated)", "upd_protect", upd_cfg["protect"])
        # ---- Text-to-speech (Kokoro). "Test voice" speaks using the values typed below.
        section("Text-to-speech (Kokoro, runs on the CPU)")
        tts = self.speaker.settings()
        tts_vars = {}
        for key, label in (("enabled", "Enable speech"),
                           ("auto_speak", "Speak replies automatically (otherwise Ctrl+S in the response window)"),
                           ("speak_telegram", "Also speak replies to Telegram prompts on this computer"),
                           ("stop_on_close", "Stop speaking when the response window is closed")):
            tts_vars[key] = tk.BooleanVar(value=bool(tts[key]))
            tk.Checkbutton(inner, text=label, variable=tts_vars[key], bg=BG, fg=FG,
                           selectcolor="#222222", activebackground=BG, activeforeground=FG,
                           highlightthickness=0, bd=0, font=self.small).pack(anchor="w", padx=16)
        field("Voice", "tts_voice", tts["voice"])
        tk.Label(inner, text="Available: " + ", ".join(self.speaker.list_voices()), bg=BG, fg=DIM,
                 font=self.tiny, wraplength=600, justify="left").pack(anchor="w", padx=16, pady=(2, 0))
        field("Speed (0.5 to 2.0)", "tts_speed", tts["speed"])
        field("Volume (0 to 2, 1 = normal)", "tts_volume", tts["volume"])
        field("Language (auto = from the voice name, or e.g. en-us, en-gb, fr-fr)", "tts_lang", tts["lang"])
        field("Audio player (auto, or a command such as paplay)", "tts_player", tts["player"])
        field("Model file", "tts_model", tts["model_path"])
        field("Voices file", "tts_voices", tts["voices_path"])

        def test_voice():
            try:
                self.speaker.speak(
                    "Hello! This is how I sound. The quick brown fox jumps over the lazy dog.",
                    force=True, voice=fields["tts_voice"].get().strip(),
                    speed=float(fields["tts_speed"].get()), volume=float(fields["tts_volume"].get()),
                    lang=fields["tts_lang"].get().strip() or "auto", player=fields["tts_player"].get().strip() or "auto")
            except ValueError:
                messagebox.showerror("Invalid setting", "Speed and volume must be numbers.", parent=win)
        flat_button(inner, "Test voice", test_voice, font=self.small).pack(anchor="w", padx=16, pady=(8, 0))

        section("Prompts")
        for key, title in (
            ("shared_system", "Shared prompt (sent to ALL models, before their own prompt)"),
            ("runner_system", "Runner system prompt"), ("router", "Routing / classification prompt"),
            ("basic_system", "Basic system prompt"), ("deep_system", "Deep system prompt")
        ):
            field(title, key, self.config["prompts"].get(key, ""), True, 6)

        def save():
            try:
                context = int(fields["context"].get())
                temperature = float(fields["temperature"].get())
                max_tokens = int(fields["max_tokens"].get())
                if context < 512 or max_tokens < 1:
                    raise ValueError("Context length must be at least 512 and max tokens at least 1.")
                memory_cfg = {"default_on": bool(mem_default.get()),
                              "max_turns": int(fields["mem_turns"].get()),
                              "max_chars": int(fields["mem_chars"].get())}
                if memory_cfg["max_turns"] < 1 or memory_cfg["max_chars"] < 200:
                    raise ValueError("Memory must keep at least 1 exchange and 200 characters.")
                clock_new = {"enabled": bool(clock_on.get()), "show_timezone": bool(clock_tz.get()),
                             "format": fields["clock_format"].get()}
                telegram_token = fields["telegram_token"].get().strip()
                telegram_ids = []
                for item in fields["telegram_users"].get().split(","):
                    item = item.strip()
                    if item:
                        user_id = int(item)
                        if user_id <= 0:
                            raise ValueError("Telegram user IDs must be positive integers.")
                        telegram_ids.append(user_id)
                if telegram_on.get() and (not telegram_token or not telegram_ids):
                    raise ValueError("Telegram needs a bot token and at least one allowed user ID.")
                if not clock_new["format"].strip():
                    raise ValueError("The clock format cannot be empty (turn the clock off instead).")
                datetime.datetime.now().strftime(clock_new["format"])
                reminders_new = {"folder": fields["rem_folder"].get().strip() or "reminders",
                                 "start_with_app": bool(rem_start.get()), "play_audio": bool(rem_audio.get()),
                                 "take_focus": bool(rem_focus.get()), "launch_app_for_tasks": bool(rem_launch.get()),
                                 "poll_seconds": int(fields["rem_poll"].get()),
                                 "auto_close_s": int(fields["rem_close"].get()),
                                 "cascade_px": int(fields["rem_cascade"].get()),
                                 "snooze_minutes": int(fields["rem_snooze"].get()),
                                 "telegram_notify": bool(rem_tg.get()),
                                 "telegram_task_output": bool(rem_tg_task.get()),
                                 "expire_after_min": int(fields["rem_expire"].get())}
                if (reminders_new["poll_seconds"] < 1 or reminders_new["auto_close_s"] < 0
                        or reminders_new["snooze_minutes"] < 1 or reminders_new["cascade_px"] < 0
                        or reminders_new["expire_after_min"] < 0):
                    raise ValueError("Reminders: check interval and snooze must be at least 1, auto-close and offset at least 0.")
                updates_cfg = {"enabled": bool(upd_on.get()), "verify_import": bool(upd_verify.get()),
                               "folder": fields["upd_folder"].get().strip() or "updates",
                               "keep_backups": int(fields["upd_backups"].get()),
                               "on_modified": fields["upd_modified"].get().strip().lower(),
                               "protect": fields["upd_protect"].get().strip()}
                if updates_cfg["keep_backups"] < 1 or updates_cfg["on_modified"] not in ("overwrite", "skip"):
                    raise ValueError("Keep at least 1 backup, and answer 'overwrite' or 'skip' for edited files.")
                command_cfg = {c.name: {key: fields[f"cmd:{c.name}:{key}"].get().strip()
                                        for key in c.defaults} for c in commands.commands}
                commands.validate(command_cfg)  # Raises ValueError with a readable message.
                self.config["lm_studio"]["base_url"] = fields["url"].get().strip()
                self.config["lm_studio"]["api_token"] = fields["token"].get().strip()
                for role in ("runner", "basic", "deep"):
                    self.config["models"][role] = fields[role].get().strip()
                self.config["model_options"].update(
                    context_length=context, temperature=temperature, max_tokens=max_tokens)
                for key in ("shared_system", "runner_system", "router", "basic_system", "deep_system"):
                    self.config["prompts"][key] = fields[key].get("1.0", "end-1c")
                self.config["memory"] = memory_cfg
                self.config["telegram"] = {"enabled": bool(telegram_on.get()),
                                           "bot_token": telegram_token,
                                           "allowed_user_ids": sorted(set(telegram_ids))}
                live_ms = int(fields["live_ms"].get())
                if live_ms != 0 and live_ms < 200:
                    raise ValueError("Live window refresh must be 0 (off) or at least 200 ms.")
                self.config.setdefault("ui", {})["live_refresh_ms"] = live_ms
                self.config["commands"] = command_cfg
                self.config["updates"] = updates_cfg
                self.config["clock"] = clock_new
                self.config["reminders"] = reminders_new
                # Tools: cast each setting back to the type of the tool's default.
                tools_cfg = self.config.setdefault("tools", {})
                tools_cfg["max_rounds"] = max(0, int(fields["tool_rounds"].get()))
                for tool in registry.configurable():
                    access = tools_cfg.setdefault("access", {}).setdefault(tool.name, {})
                    for role in ROLES:
                        access[role] = bool(access_vars[(tool.name, role)].get())
                    values = tools_cfg.setdefault("settings", {}).setdefault(tool.name, {})
                    for key, default in tool.defaults.items():
                        values[key] = type(default)(fields[f"tool:{tool.name}:{key}"].get().strip())
                # Text-to-speech
                speed, volume = float(fields["tts_speed"].get()), float(fields["tts_volume"].get())
                if not 0.5 <= speed <= 2.0 or not 0.0 <= volume <= 2.0:
                    raise ValueError("Speech speed must be 0.5 to 2.0 and volume 0 to 2.")
                self.config.setdefault("tts", {}).update(
                    {k: bool(v.get()) for k, v in tts_vars.items()},
                    voice=fields["tts_voice"].get().strip(), speed=speed, volume=volume,
                    lang=fields["tts_lang"].get().strip() or "auto",
                    player=fields["tts_player"].get().strip() or "auto",
                    model_path=fields["tts_model"].get().strip(),
                    voices_path=fields["tts_voices"].get().strip())
                save_config(self.config)
            except (ValueError, OSError) as exc:
                messagebox.showerror("Invalid setting", str(exc), parent=win)
                return
            messagebox.showinfo(
                "Settings",
                "Saved. Restart the assistant to apply Telegram, model and memory start-up changes.", parent=win)
            win.destroy()

        def test():
            try:
                test_config = dict(self.config)
                test_config["lm_studio"] = dict(self.config["lm_studio"])
                test_config["lm_studio"]["base_url"] = fields["url"].get().strip()
                test_config["lm_studio"]["api_token"] = fields["token"].get().strip()
                LMStudio(test_config).test_connection()
                messagebox.showinfo("Connection", "LM Studio API is reachable.", parent=win)
            except Exception as exc:
                messagebox.showerror("Connection failed", str(exc), parent=win)

        buttons = tk.Frame(inner, bg=BG)
        buttons.pack(fill="x", padx=16, pady=18)
        flat_button(buttons, "Test connection", test, font=self.small).pack(side="left")
        flat_button(buttons, "Save settings", save, primary=True, font=self.small).pack(side="right")
        self._make_popup(win)
        return win

    # ---- shutdown ---------------------------------------------------------

    def close(self):
        # Hide the window right away, but keep the process alive until the models we
        # loaded are unloaded (the old version exited first and killed the unload thread).
        if self._closing:
            return
        self._closing = True
        presenter.set_handler(None)
        reminders.set_renderer(None)
        self.telegram.stop()
        self.speaker.shutdown()
        self.root.withdraw()  # Disappear instantly; unload models in the background.
        worker = threading.Thread(target=self.orchestrator.shutdown, daemon=True)
        worker.start()
        deadline = time.monotonic() + 20  # Don't hang forever if LM Studio is unresponsive.

        def wait():
            if worker.is_alive() and time.monotonic() < deadline:
                self.root.after(100, wait)
            else:
                self.root.destroy()
        wait()
