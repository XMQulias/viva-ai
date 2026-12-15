"""show_window: lets the model open a small window to show the user a file or some text.

The model only supplies WHAT to show; layout, delay between windows and so on are settings
(see `defaults`), applied by app/viewer.py on the UI thread. Files come from the Workspace
folder (same sandbox rules as the file tools), so this tool needs no extra permissions and
can show the user text, and PNG or GIF images. It only ever shows things to the user: nothing
it displays is sent back to the model.
"""
from __future__ import annotations

from .. import presenter
from .base import Tool, ToolError
from .workspace import BINARY_SNIFF_BYTES, MAX_READ_FILE_BYTES, rel, resolve, workspace_root

IMAGE_MAGIC = {".png": b"\x89PNG\r\n\x1a\n", ".gif": b"GIF8"}


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class ShowWindow(Tool):
    name = "show_window"
    description = ("Open a small window on the user's screen to show them something: a file from "
                   "the workspace (give 'path') or some text (give 'text'). Use it when the user "
                   "asks to see, open or show something. The user sees it directly, so do not "
                   "repeat its content in your answer.")
    parameters = {"type": "object", "properties": {
        "path": {"type": "string", "description": "Workspace file to show: text, .png or .gif."},
        "text": {"type": "string", "description": "Text to show, if there is no file."},
        "title": {"type": "string", "description": "Window title (optional)."}}}
    default_access = ("basic", "deep")
    hint = "shows a file or text to the user in a window"
    router_hint = ("Requests to show, open or display a file or text in a window must be delegated: "
                   "only \"basic\" and \"deep\" can open windows, you cannot.")
    inherits = {"workspace_folder": ("open_workspace", "folder")}  # One workspace location only.
    # Whole numbers only (Settings types values from these). 1 = yes, 0 = no.
    defaults = {"delay_ms": 1000, "max_open": 6, "auto_close_s": 0, "max_chars": 20000,
                "max_width_chars": 100, "max_height_lines": 35, "cascade_px": 28,
                "wrap": 1, "reuse": 1, "take_focus": 1}
    setting_help = {
        "delay_ms": "pause between windows when several open at once",
        "max_open": "most windows open (and waiting) at once; the oldest closes first",
        "auto_close_s": "close each window after this many seconds; 0 = never",
        "max_chars": "longest text shown; the rest is cut",
        "max_width_chars": "widest a window gets, in characters (also limited by the screen)",
        "max_height_lines": "tallest a window gets, in lines (also limited by the screen)",
        "cascade_px": "offset between windows opened together; 0 = same spot",
        "wrap": "1 = wrap long lines, 0 = keep them on one line",
        "reuse": "1 = showing the same file again refreshes its window instead of opening another",
        "take_focus": "1 = new windows take keyboard focus (so Esc closes them)",
    }

    def status(self, args):
        return "Opening a window…"

    def run(self, args, settings):
        return self._show(args, settings, None)

    def run_ctx(self, args, settings, context):
        # Telegram has no desktop window surface. Send the requested content as a separate
        # Telegram message instead, then let the normal assistant response follow.
        if context.get("source") == "telegram":
            return self._show(args, settings, context)
        return self._show(args, settings, None)

    def _show(self, args, settings, transport_context):
        title = str(args.get("title") or "").strip()
        path_arg = str(args.get("path") or "").strip()
        if path_arg:
            kind, content, shown, key = self._from_file(path_arg, settings)
            title = title or shown
        elif str(args.get("text") or "").strip():
            kind, content, key = "text", self._clip(str(args["text"]), settings), None
            title = title or "VivaAI"
            key = f"text:{title}"
        else:
            raise ToolError("Give 'path' (a workspace file) or 'text' to show.")
        if transport_context is not None:
            send_window = transport_context.get("send_window")
            if not callable(send_window):
                raise ToolError("Telegram delivery is unavailable for this request.")
            try:
                send_window(kind, title, content)
            except Exception as exc:
                raise ToolError(f"Could not send the window content to Telegram ({type(exc).__name__}).") from exc
            return (f"Sent '{title}' to the user as a separate Telegram message. Do not repeat "
                    "its content in your reply; briefly confirm that it was sent.")

        if not presenter.available():
            raise ToolError("There is no screen to show windows on.")
        spec = presenter.WindowSpec(kind, title, content, key, dict(settings))
        try:
            presenter.show(spec, _int(settings.get("max_open"), 6))
        except presenter.PresenterError as exc:
            raise ToolError(str(exc).capitalize() + ".")
        return (f"Showing '{title}' to the user in a window. They can see it, so do not repeat "
                "its content; just tell them briefly what you opened.")

    @staticmethod
    def _clip(text, settings):
        limit = max(200, _int(settings.get("max_chars"), 20000))
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + f"\n\n… [{len(text) - limit} more characters not shown]"

    def _from_file(self, path_arg, settings):
        """Read a workspace file -> (kind, content, display name, window key)."""
        root = workspace_root({"folder": settings.get("workspace_folder") or "workspace"})
        path = resolve(root, path_arg)
        name = rel(root, path)
        if not path.exists():
            raise ToolError(f"No such file '{name}' in the workspace. Use open_workspace to see "
                            "which files exist.")
        if path.is_dir():
            raise ToolError(f"'{name}' is a folder, not a file.")
        if path.stat().st_size > MAX_READ_FILE_BYTES:
            raise ToolError(f"'{name}' is too large to show.")
        data = path.read_bytes()
        magic = IMAGE_MAGIC.get(path.suffix.lower())
        if magic and data.startswith(magic):
            return "image", str(path), path.name, f"file:{name}"
        if b"\0" in data[:BINARY_SNIFF_BYTES]:
            raise ToolError(f"'{name}' is a binary file. Only text, .png and .gif can be shown.")
        return "text", self._clip(data.decode("utf-8", errors="replace"), settings), path.name, f"file:{name}"


TOOLS = [ShowWindow()]
