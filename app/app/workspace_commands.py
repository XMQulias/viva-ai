"""Manual workspace management for the user: /list /show /write /overwrite /move /remove.

These are answered by code (no model, nothing is remembered) and work on the same sandboxed
folder as the AI's file tools, using the same path rules (app/tools/workspace.py): every path is
resolved and must stay inside the workspace. They do not depend on the models' tool access boxes.

    /list [folder]              what is in the workspace (or a subfolder)
    /show <file>                the file's text in a window
    /write <file> <text>        create a NEW file (refuses to replace one)
    /overwrite <file> <text>    create or replace a file
    /move <from> <to>           move or rename; into <to> if that is an existing folder
    /remove <path>              delete a file or an empty folder (/remove settings can allow folders)

A path with spaces goes in quotes: /move "my notes.md" archive/. Text after the path may span lines.
"""
from __future__ import annotations

import shutil

from .reminders import LocalResult
from .tools.base import ToolError
from .tools.workspace import MAX_READ_FILE_BYTES, BINARY_SNIFF_BYTES, listing, rel, resolve, workspace_root

ACTIONS = ("list", "show", "write", "overwrite", "move", "remove")


def split_arg(text: str):
    """'"a b.md" rest of line' -> ('a b.md', 'rest of line'). Quotes are optional."""
    text = text.strip()
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        if end > 0:
            return text[1:end], text[end + 1:].strip()
    first, _, rest = text.partition(" ")
    first, newline, tail = first.partition("\n")  # "path\ncontent": the newline also ends the path.
    return first, (tail + newline + rest).strip("\n") if newline else rest.strip()


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _need(value: str, usage: str):
    if not value:
        raise ToolError(f"Usage: {usage}")


# ---- one function per command; each returns the text to show ----------------------------

def _list(root, arg, ws, cmd):
    base = resolve(root, arg.strip().strip("\"'"))
    if not base.is_dir():
        raise ToolError(f"No such folder: {rel(root, base) if base != root else '.'}")
    return listing(root, base, max(1, _int(cmd.get("max_entries"), 200)))


def _show(root, arg, ws, cmd):
    name, _ = split_arg(arg)
    _need(name, "/show <file>")
    path = resolve(root, name)
    if not path.is_file():
        raise ToolError(f"No such file: {name}")
    if path.stat().st_size > MAX_READ_FILE_BYTES:
        raise ToolError(f"'{rel(root, path)}' is too large to show.")
    data = path.read_bytes()
    if b"\0" in data[:BINARY_SNIFF_BYTES]:
        raise ToolError(f"'{rel(root, path)}' is a binary file, not text.")
    text = data.decode("utf-8", errors="replace")
    limit = max(100, _int(cmd.get("max_chars"), 20000))
    if len(text) > limit:
        text = text[:limit] + f"\n[… cut at {limit} of {len(data)} characters; raise max_chars in Settings]"
    return text or "(empty file)"


def _write(root, arg, ws, cmd, replace=False):
    name, content = split_arg(arg)
    _need(name, "/overwrite <file> <text>" if replace else "/write <file> <text>")
    if replace and not content:
        raise ToolError("/overwrite needs the new text after the file name.")
    path = resolve(root, name)
    shown = rel(root, path) if path != root else "."
    if path == root or path.is_dir():
        raise ToolError(f"'{shown}' is a folder. Give a file name.")
    if path.exists() and not replace:
        raise ToolError(f"'{shown}' already exists. Use /overwrite to replace it.")
    limit = max(1, _int(ws.get("max_write_kb"), 256)) * 1024
    if len(content.encode("utf-8")) > limit:
        raise ToolError(f"Text is too large (limit {limit // 1024} KB, see Workspace settings).")
    existed = path.exists()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
    except OSError as exc:
        raise ToolError(f"Could not write '{shown}' ({exc.strerror or exc}).")
    return f"{'Replaced' if existed else 'Created'} {shown} ({len(content)} characters)."


def _overwrite(root, arg, ws, cmd):
    return _write(root, arg, ws, cmd, replace=True)


def _move(root, arg, ws, cmd):
    source, rest = split_arg(arg)
    target, _ = split_arg(rest)
    _need(source and target, "/move <from> <to>")
    src, dst = resolve(root, source), resolve(root, target)
    if src == root or not src.exists():
        raise ToolError(f"No such file or folder: {source}")
    if dst.is_dir():
        dst = dst / src.name  # Like `mv`: moving into an existing folder keeps the name.
    if dst.exists():
        raise ToolError(f"'{rel(root, dst)}' already exists. Remove it first or pick another name.")
    if dst == src or dst.is_relative_to(src):
        raise ToolError("A folder cannot be moved into itself.")
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    except OSError as exc:
        raise ToolError(f"Could not move it ({exc.strerror or exc}).")
    return f"Moved {rel(root, src) if src.exists() else source} → {rel(root, dst)}."


def _remove(root, arg, ws, cmd):
    name, _ = split_arg(arg)
    _need(name, "/remove <file or empty folder>")
    path = resolve(root, name)
    if path == root:
        raise ToolError("The workspace folder itself cannot be removed.")
    if not path.exists():
        raise ToolError(f"No such file or folder: {name}")
    shown = rel(root, path)
    try:
        if path.is_dir() and not path.is_symlink():
            if str(cmd.get("recursive", "no")).strip().lower() in ("yes", "true", "1", "on"):
                shutil.rmtree(path)
            else:
                path.rmdir()
        else:
            path.unlink()
    except OSError:
        raise ToolError(f"Folder '{shown}' is not empty. Remove its files first "
                        "(or set 'recursive' to yes under the remove command in Settings).")
    return f"Removed {shown}."


HANDLERS = {"list": _list, "show": _show, "write": _write, "overwrite": _overwrite,
            "move": _move, "remove": _remove}
# Results shown in a window (long text) instead of the status line.
WINDOWED = {"list": "Workspace", "show": None}


def run(action: str, arg: str, ws_settings: dict, cmd_settings: dict) -> LocalResult:
    """Carry out one command. Errors become a message, never an exception."""
    try:
        root = workspace_root(ws_settings)
        text = HANDLERS[action](root, arg, ws_settings, cmd_settings)
    except ToolError as exc:
        return LocalResult(str(exc))
    if action in WINDOWED:
        title = WINDOWED[action] or (split_arg(arg)[0] or "File")
        return LocalResult(text, window=title)
    return LocalResult(text)
