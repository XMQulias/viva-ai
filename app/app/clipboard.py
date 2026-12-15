"""Read an image from the system clipboard.

Tk cannot read image data from the clipboard on its own (it mangles binary data and
fails on large transfers), so images are read by other means. Backends, tried in order:

  1. wl-paste    - only if on a Wayland session AND installed (Arch: wl-clipboard)
  2. native X11  - talks to libX11 directly through ctypes. Needs NOTHING installed.
                   This is the main path: Tk apps run on X11 (via XWayland on KDE Wayland),
                   and KWin keeps the X11 clipboard in sync with the Wayland one.
  3. xclip       - optional fallback if installed
  4. Pillow      - only on non-Linux platforms (Windows / macOS)
"""
from __future__ import annotations

import ctypes
import ctypes.util
import io
import os
import shutil
import subprocess
import sys
import time

from .attachments import MAX_IMAGE_BYTES, ImageAttachment, human_size, sniff_mime

# Preference order when the clipboard offers several image formats.
IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp")
TIMEOUT_SECONDS = 5


class ClipboardUnavailable(RuntimeError):
    """No usable way to read the clipboard was found on this system."""


class ClipboardImageTooLarge(RuntimeError):
    pass


def _run(cmd: list[str]) -> bytes | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _pick_type(offered: list[str]) -> str | None:
    offered_set = {t.strip().lower() for t in offered}
    for wanted in IMAGE_TYPES:
        if wanted in offered_set:
            return wanted
    # Some apps use unusual image/* names; pass them through and let sniffing decide.
    return next((t for t in sorted(offered_set) if t.startswith("image/")), None)


def _read_wayland() -> bytes | None:
    listing = _run(["wl-paste", "--list-types"])
    if not listing:
        return None
    mime = _pick_type(listing.decode("utf-8", "replace").splitlines())
    return _run(["wl-paste", "--no-newline", "--type", mime]) if mime else None


def _read_x11() -> bytes | None:
    listing = _run(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"])
    if not listing:
        return None
    mime = _pick_type(listing.decode("utf-8", "replace").splitlines())
    return _run(["xclip", "-selection", "clipboard", "-t", mime, "-o"]) if mime else None


# ---- native X11 clipboard reader (ctypes, no external tools) ------------------
#
# How X11 clipboard transfer works, briefly: we ask the clipboard owner to convert the
# CLIPBOARD selection to a target (first "TARGETS" = list of formats, then "image/png").
# The owner writes the data into a property on our window and sends us SelectionNotify.
# If the data is big the owner uses the INCR protocol instead: it sends the data in
# chunks, signalling each one with a PropertyNotify event, ending with an empty chunk.

_PROPERTY_CHANGE_MASK = 1 << 22
_PROPERTY_NOTIFY, _SELECTION_NOTIFY = 28, 31
_PROPERTY_NEW_VALUE = 0


class _XSelectionEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("requestor", ctypes.c_ulong),
                ("selection", ctypes.c_ulong), ("target", ctypes.c_ulong),
                ("property", ctypes.c_ulong), ("time", ctypes.c_ulong)]


class _XPropertyEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong),
                ("atom", ctypes.c_ulong), ("time", ctypes.c_ulong), ("state", ctypes.c_int)]


def _load_xlib():
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        x = ctypes.CDLL(name)
    except OSError:
        return None
    c_ulong, c_int, c_void_p, c_long = ctypes.c_ulong, ctypes.c_int, ctypes.c_void_p, ctypes.c_long
    sigs = {  # name: (restype, argtypes)
        "XOpenDisplay": (c_void_p, [ctypes.c_char_p]),
        "XCloseDisplay": (c_int, [c_void_p]),
        "XDefaultRootWindow": (c_ulong, [c_void_p]),
        "XCreateSimpleWindow": (c_ulong, [c_void_p, c_ulong, c_int, c_int, ctypes.c_uint,
                                          ctypes.c_uint, ctypes.c_uint, c_ulong, c_ulong]),
        "XDestroyWindow": (c_int, [c_void_p, c_ulong]),
        "XSelectInput": (c_int, [c_void_p, c_ulong, c_long]),
        "XInternAtom": (c_ulong, [c_void_p, ctypes.c_char_p, c_int]),
        "XGetAtomName": (c_void_p, [c_void_p, c_ulong]),
        "XConvertSelection": (c_int, [c_void_p, c_ulong, c_ulong, c_ulong, c_ulong, c_ulong]),
        "XFlush": (c_int, [c_void_p]),
        "XPending": (c_int, [c_void_p]),
        "XNextEvent": (c_int, [c_void_p, c_void_p]),
        "XFree": (c_int, [c_void_p]),
        "XGetWindowProperty": (c_int, [c_void_p, c_ulong, c_ulong, c_long, c_long, c_int, c_ulong,
                                       ctypes.POINTER(c_ulong), ctypes.POINTER(c_int),
                                       ctypes.POINTER(c_ulong), ctypes.POINTER(c_ulong),
                                       ctypes.POINTER(c_void_p)]),
    }
    for fn, (res, args) in sigs.items():
        f = getattr(x, fn)
        f.restype, f.argtypes = res, args
    return x


def _read_x11_native() -> bytes | None:
    if not os.environ.get("DISPLAY"):
        return None
    x = _load_xlib()
    if x is None:
        return None
    dpy = x.XOpenDisplay(None)  # Our own connection, separate from Tk's.
    if not dpy:
        return None
    try:
        # A tiny never-shown window that receives the transferred data.
        win = x.XCreateSimpleWindow(dpy, x.XDefaultRootWindow(dpy), 0, 0, 1, 1, 0, 0, 0)
        x.XSelectInput(dpy, win, _PROPERTY_CHANGE_MASK)
        atom = lambda name: x.XInternAtom(dpy, name.encode(), 0)  # noqa: E731
        clipboard_a, prop, incr = atom("CLIPBOARD"), atom("PASTE_IMAGE_DATA"), atom("INCR")
        limit = MAX_IMAGE_BYTES

        def next_event(deadline, wanted_type):
            """Wait for the next event of one type (others are discarded)."""
            ev = (ctypes.c_long * 24)()  # XEvent is a 192-byte union; this is big enough.
            while time.monotonic() < deadline:
                if x.XPending(dpy) == 0:
                    time.sleep(0.005)
                    continue
                x.XNextEvent(dpy, ev)
                if ctypes.cast(ev, ctypes.POINTER(ctypes.c_int)).contents.value == wanted_type:
                    return ev
            return None

        def read_property(delete):
            """Read our property. Returns (type_atom, format, raw_bytes_or_atoms)."""
            t, fmt, n, after = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_ulong(), ctypes.c_ulong()
            ptr = ctypes.c_void_p()
            status = x.XGetWindowProperty(dpy, win, prop, 0, limit // 4 + 1024, 1 if delete else 0,
                                          0, ctypes.byref(t), ctypes.byref(fmt), ctypes.byref(n),
                                          ctypes.byref(after), ctypes.byref(ptr))
            if status != 0 or not ptr.value:
                return None, 0, b""
            try:
                if after.value:
                    raise ClipboardImageTooLarge(
                        f"Image is larger than {human_size(MAX_IMAGE_BYTES)}.")
                if fmt.value == 32:  # Xlib hands 32-bit items back as C longs.
                    arr = (ctypes.c_ulong * n.value).from_address(ptr.value)
                    return t.value, 32, list(arr)
                return t.value, fmt.value, ctypes.string_at(ptr.value, n.value * (fmt.value // 8))
            finally:
                x.XFree(ptr)

        def convert(target_atom, timeout=TIMEOUT_SECONDS):
            """Ask the owner for `target_atom`; returns its data (bytes / atom list) or None."""
            deadline = time.monotonic() + timeout
            x.XConvertSelection(dpy, clipboard_a, target_atom, prop, win, 0)
            x.XFlush(dpy)
            ev = next_event(deadline, _SELECTION_NOTIFY)
            if ev is None:
                return None  # Owner never answered.
            sel = ctypes.cast(ev, ctypes.POINTER(_XSelectionEvent)).contents
            if sel.property == 0:
                return None  # Owner refused this format (or clipboard is empty).
            type_atom, _fmt, data = read_property(delete=True)  # Deleting also starts INCR.
            if type_atom != incr:
                return data
            # INCR: collect chunks until the owner sends a zero-length one.
            chunks, total = [], 0
            while True:
                pev = next_event(time.monotonic() + timeout, _PROPERTY_NOTIFY)
                if pev is None:
                    return None
                pe = ctypes.cast(pev, ctypes.POINTER(_XPropertyEvent)).contents
                if pe.window != win or pe.atom != prop or pe.state != _PROPERTY_NEW_VALUE:
                    continue
                _t, _f, chunk = read_property(delete=True)
                if not chunk:
                    return b"".join(chunks)
                total += len(chunk)
                if total > limit:
                    raise ClipboardImageTooLarge(
                        f"Image is larger than {human_size(MAX_IMAGE_BYTES)}.")
                chunks.append(chunk)

        # Step 1: which formats does the clipboard offer?
        atoms = convert(atom("TARGETS"))
        if not atoms or isinstance(atoms, bytes):
            return None
        names = []
        for a in atoms:
            raw = x.XGetAtomName(dpy, a)
            if raw:
                names.append(ctypes.string_at(raw).decode("utf-8", "replace"))
                x.XFree(raw)
        mime = _pick_type(names)
        if mime is None:
            return None  # Clipboard has text (or nothing), but no image.
        # Step 2: fetch the image itself.
        data = convert(atom(mime))
        return data if isinstance(data, bytes) else None
    except ClipboardImageTooLarge:
        raise
    except Exception:
        return None  # Any X11 hiccup: let the next backend try.
    finally:
        x.XCloseDisplay(dpy)


def _read_pillow() -> bytes | None:
    try:
        from PIL import Image, ImageGrab
    except ImportError:
        return None
    try:
        grabbed = ImageGrab.grabclipboard()
        if isinstance(grabbed, list) and grabbed:  # File(s) copied in a file manager.
            grabbed = Image.open(grabbed[0])
            grabbed.load()
        if not isinstance(grabbed, Image.Image):
            return None
        buffer = io.BytesIO()
        grabbed.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:
        return None


def _backends() -> list:
    backends = []
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        backends.append(_read_wayland)  # Optional: native Wayland if the tool is installed.
    if sys.platform.startswith("linux"):
        backends.append(_read_x11_native)  # Main path, no install needed.
        if shutil.which("xclip"):
            backends.append(_read_x11)
    else:
        backends.append(_read_pillow)  # Windows / macOS.
    return backends


def read_image() -> ImageAttachment | None:
    """Return the clipboard image, or None if the clipboard holds no image.

    Raises ClipboardUnavailable if no clipboard tool exists, and
    ClipboardImageTooLarge if the image exceeds the attachment cap.
    """
    backends = _backends()
    if not backends:
        raise ClipboardUnavailable(
            "Image paste is unavailable on this system (no X11 display found). "
            "On Arch: sudo pacman -S wl-clipboard"
        )
    for backend in backends:
        data = backend()
        if not data:
            continue
        mime = sniff_mime(data)
        if mime is None:
            continue  # Clipboard claimed an image but the bytes aren't one we recognise.
        if len(data) > MAX_IMAGE_BYTES:
            raise ClipboardImageTooLarge(
                f"Image is {human_size(len(data))}; the limit is {human_size(MAX_IMAGE_BYTES)}."
            )
        return ImageAttachment(data=data, mime=mime)
    return None
