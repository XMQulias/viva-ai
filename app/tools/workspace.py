"""Workspace: a folder the model may read and write freely, unlocked only when needed.

How it works (see also Orchestrator._completion):
  1. Models are offered ONE extra tool, `open_workspace`: a few words of context, nothing else.
  2. When a model calls it, the request is restarted from scratch with the file tools added and
     a short note (the folder's contents) in the system prompt. The model never sees its tool
     list change mid-answer and does not carry over its earlier reasoning.
  3. The next request starts locked again.

Inside the folder there are no restrictions. The folder's EDGE is strict, though: every path is
resolved (symlinks included) and anything outside the workspace is refused, because small
models do emit `../` and absolute paths. The size limits below are sanity limits, not content
filters. There is deliberately no tool that executes anything.

The five tools share one set of settings, defined on the gateway (`open_workspace`), which is
the only one of them listed in Settings.
"""
from __future__ import annotations

import os
from pathlib import Path

from ..config import ROOT
from .base import Tool, ToolError

GROUP = "workspace"
MAX_READ_FILE_BYTES = 4_000_000   # Files bigger than this are refused instead of read into memory.
BINARY_SNIFF_BYTES = 8192


# ---- helpers --------------------------------------------------------------------------

def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y")
    return bool(value)


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def workspace_root(settings: dict) -> Path:
    """The workspace folder (created on first use). Relative paths are inside the project."""
    folder = Path(str(settings.get("folder") or "workspace").strip()).expanduser()
    root = (folder if folder.is_absolute() else ROOT / folder).resolve()
    try:
        home = Path.home().resolve()
    except RuntimeError:
        home = None
    if root == Path(root.anchor) or root == home:
        raise ToolError("The workspace folder setting points at the filesystem root or the home "
                        "folder. Choose a dedicated folder in Settings.")
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"Cannot create the workspace folder ({exc.strerror or exc}).")
    return root


def resolve(root: Path, raw) -> Path:
    """Turn a model-supplied path into a real path inside `root`, or raise ToolError.

    Lenient about common small-model habits ("/notes.md", "./notes.md", "workspace/notes.md",
    the full path of the folder), strict about escaping: the result is resolved, so `..` and
    symlinks pointing outside are caught.
    """
    text = str(raw or "").strip().replace("\\", "/")
    if text and Path(text).is_absolute():
        try:
            text = Path(text).relative_to(root).as_posix()   # Full path of something inside.
        except ValueError:
            pass                                             # Otherwise "/x" just means "x".
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if parts and parts[0] == root.name and not (root / parts[0]).exists():
        parts = parts[1:]                                    # "workspace/notes.md"
    target = root.joinpath(*parts).resolve()
    if not target.is_relative_to(root):
        raise ToolError("That path is outside the workspace. Use a path relative to the workspace.")
    return target


def rel(root: Path, target: Path) -> str:
    return target.relative_to(root).as_posix()


def listing(root: Path, base: Path, limit: int) -> str:
    """Files and folders under `base`, one per line as a path relative to `root`."""
    entries, more = [], False
    for dirpath, dirnames, filenames in os.walk(base):   # Symlinked folders are not followed.
        dirnames.sort()
        rel_dir = Path(dirpath).relative_to(root)
        items = [(rel_dir / d).as_posix() + "/" for d in dirnames]
        for name in sorted(filenames):
            try:
                size = (Path(dirpath) / name).lstat().st_size
            except OSError:
                size = 0
            items.append(f"{(rel_dir / name).as_posix()} ({_fmt_size(size)})")
        for item in items:
            if len(entries) >= limit:
                more = True
                break
            entries.append(item)
        if more:
            break
    if not entries:
        return "(empty)"
    if more:
        entries.append("… more not shown (list a subfolder to see them)")
    return "\n".join(entries)


def _short(args: dict) -> str:
    return str(args.get("path") or "").strip()[:60]


# ---- the gateway ----------------------------------------------------------------------

class OpenWorkspace(Tool):
    name = "open_workspace"
    description = ("Call this FIRST whenever the request involves reading, creating, editing, "
                   "listing or saving files. It gives you the file tools. Takes no arguments. "
                   "Do not call it for anything else.")
    unlocks = GROUP
    hint = "call it first if you need to read or save files"
    router_hint = ("Requests that involve reading, creating, editing, listing or saving files "
                   "must be delegated: only \"basic\" and \"deep\" have file access, you do not.")
    default_access = ("basic", "deep")
    defaults = {"folder": "workspace", "max_read_chars": 3500, "max_write_kb": 256, "max_list": 40}
    setting_help = {
        "folder": "relative to the project folder, or an absolute path; created if missing",
        "max_read_chars": "most text read_file returns per call; keep below the max result chars",
        "max_write_kb": "largest single write_file call, in KB",
        "max_list": "most entries shown when listing files",
    }

    def status(self, args):
        return "Opening workspace…"

    def run(self, args, settings):
        root = workspace_root(settings)
        files = listing(root, root, max(1, _int(settings["max_list"], 40)))
        return ("Workspace is open: a folder you may freely read, create, edit and delete files "
                "in. Use paths relative to it, like notes.md or projects/todo.txt.\n"
                f"Files in it now:\n{files}\n"
                "Use the file tools now to carry out the user's request, then answer the user.")


# ---- the file tools (hidden until open_workspace is called) ----------------------------

class _FileTool(Tool):
    group = GROUP


class ListFiles(_FileTool):
    name = "list_files"
    description = "List the files and folders in the workspace, or in one of its subfolders."
    parameters = {"type": "object", "properties": {
        "path": {"type": "string", "description": "Subfolder to list (default: the whole workspace)."}}}

    def status(self, args):
        return f"Listing files {_short(args)}".strip()

    def run(self, args, settings):
        root = workspace_root(settings)
        base = resolve(root, args.get("path"))
        if not base.exists():
            raise ToolError(f"No such folder: {rel(root, base)}.")
        if not base.is_dir():
            raise ToolError(f"'{rel(root, base)}' is a file, not a folder.")
        return listing(root, base, max(1, _int(settings["max_list"], 40)))


class ReadFile(_FileTool):
    name = "read_file"
    description = "Read a text file from the workspace. Long files are cut; use 'start' to continue."
    parameters = {"type": "object", "properties": {
        "path": {"type": "string", "description": "File path relative to the workspace."},
        "start": {"type": "integer", "description": "Character offset to continue from (default 0)."}},
        "required": ["path"]}

    def status(self, args):
        return f"Reading {_short(args)}"

    def run(self, args, settings):
        root = workspace_root(settings)
        if not str(args.get("path") or "").strip():
            raise ToolError("Missing 'path'.")
        path = resolve(root, args.get("path"))
        name = rel(root, path)
        if not path.exists():
            raise ToolError(f"No such file: {name}. Use list_files to see what exists.")
        if path.is_dir():
            raise ToolError(f"'{name}' is a folder. Use list_files to see inside it.")
        size = path.stat().st_size
        if size > MAX_READ_FILE_BYTES:
            raise ToolError(f"'{name}' is too large to read ({_fmt_size(size)}).")
        data = path.read_bytes()
        if b"\0" in data[:BINARY_SNIFF_BYTES]:
            raise ToolError(f"'{name}' is a binary file, not text.")
        text = data.decode("utf-8", errors="replace")
        total = len(text)
        if total == 0:
            return f"{name}: (empty file)"
        start = max(0, _int(args.get("start"), 0))
        if start >= total:
            raise ToolError(f"'start' is past the end of the file ({total} characters).")
        limit = max(200, _int(settings["max_read_chars"], 3500))
        end = min(total, start + limit)
        if end < total:  # Cut at a line boundary near the limit, not mid-line.
            cut = text.rfind("\n", start, end) + 1
            end = cut if cut > start + limit * 0.6 else end
        if start == 0 and end == total:
            return text
        more = f"; call again with start={end} for more" if end < total else ""
        return f"[{name}: characters {start}-{end} of {total}{more}]\n{text[start:end]}"


class WriteFile(_FileTool):
    name = "write_file"
    description = ("Create a file, or replace its whole content. Folders are created "
                   "automatically. For long content write the first part, then call again with "
                   "append=true for each next part.")
    parameters = {"type": "object", "properties": {
        "path": {"type": "string", "description": "File path relative to the workspace."},
        "content": {"type": "string", "description": "The text to write."},
        "append": {"type": "boolean", "description": "true = add to the end of the file instead of replacing it."}},
        "required": ["path", "content"]}

    def status(self, args):
        return f"Writing {_short(args)}"

    def run(self, args, settings):
        root = workspace_root(settings)
        if not str(args.get("path") or "").strip():
            raise ToolError("Missing 'path'.")
        if args.get("content") is None:
            raise ToolError("Missing 'content'.")
        content = str(args["content"])
        limit = max(1, _int(settings["max_write_kb"], 256)) * 1024
        if len(content.encode("utf-8")) > limit:
            raise ToolError(f"Content is too large for one call (limit {limit // 1024} KB). "
                            "Write it in parts: first part, then more calls with append=true.")
        path = resolve(root, args["path"])
        name = rel(root, path)
        if path == root or path.is_dir():
            raise ToolError(f"'{name}' is a folder. Give a file name.")
        append = _truthy(args.get("append"))
        existed = path.exists()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a" if append else "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
            total = path.stat().st_size
        except OSError as exc:
            raise ToolError(f"Could not write '{name}' ({exc.strerror or exc}).")
        if append:
            return f"Appended {len(content)} characters to {name} (now {_fmt_size(total)})."
        verb = "Replaced" if existed else "Created"
        return f"{verb} {name} ({_fmt_size(total)})."


class DeleteFile(_FileTool):
    name = "delete_file"
    description = "Delete a file, or an empty folder, from the workspace."
    parameters = {"type": "object", "properties": {
        "path": {"type": "string", "description": "File or folder path relative to the workspace."}},
        "required": ["path"]}

    def status(self, args):
        return f"Deleting {_short(args)}"

    def run(self, args, settings):
        root = workspace_root(settings)
        if not str(args.get("path") or "").strip():
            raise ToolError("Missing 'path'.")
        path = resolve(root, args.get("path"))
        if path == root:
            raise ToolError("The workspace folder itself cannot be deleted.")
        name = rel(root, path)
        if not path.exists():
            raise ToolError(f"No such file or folder: {name}.")
        try:
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        except OSError as exc:
            if path.is_dir():
                raise ToolError(f"Folder '{name}' is not empty. Delete the files inside it first.")
            raise ToolError(f"Could not delete '{name}' ({exc.strerror or exc}).")
        return f"Deleted {name}."


TOOLS = [OpenWorkspace(), ListFiles(), ReadFile(), WriteFile(), DeleteFile()]
