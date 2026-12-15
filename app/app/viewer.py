"""Opens the windows that tools ask for (see app/presenter.py and app/tools/show_window.py).

Three layers, so the logic can be tested without a display:
  fit_size()      how big a text window must be to show its content without scrolling
  WindowQueue     opens queued windows one at a time, a settable pause apart (no Tk inside)
  WindowManager   the Tk part: builds each window, places it, keeps track of the open ones

Windows are deliberately bare: no buttons, no scrollbar. Esc closes the focused window, the mouse
wheel and the keyboard (arrows, PgUp/PgDn, Home/End) scroll, Ctrl+C copies the selection.
"""
from __future__ import annotations

import sys
import textwrap
import time
import traceback
import tkinter as tk
from collections import deque

from . import presenter

PAD_X, PAD_Y = 16, 12   # Space between the text and the window edge, in pixels.
SCREEN_FRACTION = (0.85, 0.8)  # A window never covers more than this share of the screen.
CASCADE_STEPS = 8       # Windows opened together step diagonally, then wrap back to the start.


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def fit_size(text: str, wrap: bool, max_cols: int, max_rows: int, min_cols: int = 24, min_rows: int = 3):
    """(columns, rows, overflow) of a text box that shows `text` without scrolling, within the
    limits. `overflow` is True when the content is taller than max_rows (the user must scroll)."""
    lines = text.rstrip("\n").split("\n")
    cols = min(max(max(len(line) for line in lines), min_cols), max_cols)
    if wrap:  # Wrapped lines take several rows; textwrap closely mimics Tk's word wrapping.
        rows = sum(max(1, len(textwrap.wrap(line, cols, replace_whitespace=False,
                                            drop_whitespace=False, break_long_words=True,
                                            break_on_hyphens=False))) for line in lines)
    else:
        rows = len(lines)
    return cols, min(max(rows, min_rows), max_rows), rows > max_rows


class WindowQueue:
    """Opens queued specs one by one, never sooner than `delay_ms` after the previous one.

    The first window opens at once; the pause only separates windows. `after(ms, fn)` and
    `clock()` are injected (Tk's root.after and time.monotonic in the app), so tests can drive
    it with a fake clock. The pause is read from each spec, so Settings changes apply at once.
    """
    def __init__(self, after, opener, clock=time.monotonic):
        self.after, self.opener, self.clock = after, opener, clock
        self.pending: deque = deque()
        self._waiting = False   # True while an `after` call is scheduled.
        self._last_open = None

    @property
    def busy(self) -> bool:
        """True while windows are queued or about to open."""
        return bool(self.pending) or self._waiting

    def add(self, spec):
        self.pending.append(spec)
        self._schedule()

    def _schedule(self):
        if self._waiting or not self.pending:
            return
        wait = 0.0
        if self._last_open is not None:
            pause = max(0, _int(self.pending[0].options.get("delay_ms"), 1000)) / 1000
            wait = max(0.0, self._last_open + pause - self.clock())
        self._waiting = True
        self.after(int(wait * 1000), self._open_next)

    def _open_next(self):
        self._waiting = False
        if not self.pending:
            return
        spec = self.pending.popleft()
        self._last_open = self.clock()
        try:
            self.opener(spec)
        finally:
            self._schedule()


class WindowManager:
    def __init__(self, root, style: dict, popup, refocus, on_open=None):
        """style: bg, fg, border, font (a tkinter Font). popup(win, focus=True) makes a window a
        pop-up (the app's own helper); refocus() returns the keyboard to the prompt."""
        self.root, self.style, self.popup, self.refocus = root, style, popup, refocus
        self.on_open = on_open  # Optional: called as on_open(spec, window) after each window opens.
        self.windows: list = []  # Open windows, oldest first.
        self.queue = WindowQueue(root.after, self._open)

    def enqueue(self, spec):
        self.queue.add(spec)

    # ---- opening ------------------------------------------------------------

    def _open(self, spec):
        try:
            self._show(spec)
        except Exception:  # noqa: BLE001 - a failed window must not stop the ones behind it
            print("[window] could not open:", file=sys.stderr)
            traceback.print_exc()
        finally:
            presenter.done()

    def _show(self, spec):
        opts, position = spec.options, None
        if _int(opts.get("reuse"), 1):  # Same file again: replace its window in the same spot.
            old = next((w for w in self.windows if w.viva_key == spec.key), None)
            if old is not None:
                position = (old.winfo_x(), old.winfo_y())
                self._close(old, refocus=False)
        while len(self.windows) >= max(1, _int(opts.get("max_open"), 6)):
            self._close(self.windows[0], refocus=False)  # Oldest goes first.
        win = self._build(spec, position)
        self.windows.append(win)
        if self.on_open:
            self.on_open(spec, win)

    def _close(self, win, refocus=True):
        win.viva_quiet = not refocus
        if win.winfo_exists():
            win.destroy()

    def _build(self, spec, position):
        style, opts = self.style, spec.options
        win = tk.Toplevel(self.root)
        win.withdraw()  # Built and sized off-screen, then shown in place: no flicker.
        win.configure(bg=style["bg"])
        win.viva_key, win.viva_quiet = spec.key, False
        font = style["font"]
        char_w, line_h = max(1, font.measure("0")), max(1, font.metrics("linespace"))
        screen_w, screen_h = win.winfo_screenwidth(), win.winfo_screenheight()
        max_cols = max(24, min(_int(opts.get("max_width_chars"), 100),
                               int(screen_w * SCREEN_FRACTION[0] - 2 * PAD_X - 4) // char_w))
        max_rows = max(3, min(_int(opts.get("max_height_lines"), 35),
                              int(screen_h * SCREEN_FRACTION[1] - 2 * PAD_Y - 4) // line_h))

        content, overflow = spec.content, False
        if spec.kind == "image":
            try:
                self._image(win, spec.content, int(screen_w * SCREEN_FRACTION[0]),
                            int(screen_h * SCREEN_FRACTION[1]))
            except tk.TclError:
                content = f"This image could not be displayed ({spec.title})."
                spec = spec.__class__("text", spec.title, content, spec.key, opts)
        if spec.kind == "text":
            wrap = bool(_int(opts.get("wrap"), 1))
            overflow = self._text(win, content, wrap, max_cols, max_rows)
            refresh, every = opts.get("refresh"), _int(opts.get("refresh_ms"), 0)
            if callable(refresh) and every >= 200:  # A live window (e.g. /reminders): see _live().
                win.after(every, lambda: self._live(win, refresh, content, wrap, max_cols, max_rows, every))
        win.title(spec.title + ("  ·  scroll" if overflow else ""))

        win.update_idletasks()
        width, height = win.winfo_reqwidth(), win.winfo_reqheight()
        if position is None:  # First window centred; later ones step diagonally from there.
            step = max(0, _int(opts.get("cascade_px"), 28)) * (len(self.windows) % CASCADE_STEPS)
            position = ((screen_w - width) // 2 + step, (screen_h - height) // 2 + step)
        x = max(0, min(position[0], screen_w - width))
        y = max(0, min(position[1], screen_h - height))
        win.geometry(f"+{x}+{y}")

        win.bind("<Escape>", lambda _e: win.destroy())
        win.bind("<Destroy>", lambda e: e.widget is win and self._closed(win))
        seconds = _int(opts.get("auto_close_s"), 0)
        if seconds > 0:
            win.after(seconds * 1000, lambda: win.winfo_exists() and win.destroy())
        win.deiconify()
        self.popup(win, focus=bool(_int(opts.get("take_focus"), 1)))
        return win

    def _text(self, win, text, wrap, max_cols, max_rows):
        style = self.style
        cols, rows, overflow = fit_size(text, wrap, max_cols, max_rows)
        box = tk.Text(win, width=cols, height=rows, wrap="word" if wrap else "none",
                      bg=style["bg"], fg=style["fg"], insertbackground=style["fg"], relief="flat",
                      bd=0, highlightthickness=1, highlightbackground=style["border"],
                      highlightcolor=style["border"], font=style["font"], padx=PAD_X, pady=PAD_Y,
                      selectbackground=style["border"])
        box.insert("1.0", text.rstrip("\n").expandtabs(4))
        box.config(state="disabled")  # Read-only, but still selectable and scrollable.
        box.pack(fill="both", expand=True)
        win.viva_box = box  # Kept so a live window can update its text (see _live).

        def copy_selection(_event=None):
            try:
                selected = box.get("sel.first", "sel.last")
            except tk.TclError:
                selected = text
            self.root.clipboard_clear()
            self.root.clipboard_append(selected)
            return "break"

        for sequence in ("<Control-c>", "<Control-C>"):
            box.bind(sequence, copy_selection)
        box.bind("<Control-a>", lambda _e: (box.tag_add("sel", "1.0", "end-1c"), "break")[1])
        box.bind("<Button-1>", lambda _e: box.focus_set())
        box.focus_set()
        return overflow

    def _live(self, win, refresh, shown, wrap, max_cols, max_rows, every):
        """Re-read a live window's text every `every` ms and update it in place when it changed
        (same window, same spot, resized to fit), so it never shows things that no longer exist.
        `refresh` is a read-only function returning the new text; errors keep the old text."""
        if not win.winfo_exists():
            return
        try:
            text = str(refresh())
        except Exception:  # noqa: BLE001 - a failed refresh must not close or break the window
            text = shown
        if text != shown:
            box = win.viva_box
            cols, rows, _ = fit_size(text, wrap, max_cols, max_rows)
            box.config(state="normal", width=cols, height=rows)
            box.delete("1.0", "end")
            box.insert("1.0", text.rstrip("\n").expandtabs(4))
            box.config(state="disabled")
        win.after(every, lambda: self._live(win, refresh, text, wrap, max_cols, max_rows, every))

    def _image(self, win, path, max_w, max_h):
        image = tk.PhotoImage(file=path)  # PNG/GIF only (what Tk reads without extra libraries)
        factor = max(1, -(-image.width() // max_w), -(-image.height() // max_h))
        if factor > 1:  # Too big for the screen: shrink by a whole factor.
            image = image.subsample(factor)
        label = tk.Label(win, image=image, bg=self.style["bg"], bd=0, highlightthickness=1,
                         highlightbackground=self.style["border"])
        label.image = image  # Keep a reference or Tk discards the picture.
        label.pack()

    def _closed(self, win):
        if win in self.windows:
            self.windows.remove(win)
        if not win.viva_quiet:
            self.refocus()
