"""Installs update packages dropped into the updates folder, at startup.

An update package is a zip made by make_update.py:
    manifest.json     versions, notes, and for every file its path, SHA-256 and file mode
    files/<path>      the full new content of each added or changed file
Whole files are replaced (no fuzzy patching), so a package either matches or it does not.

Flow of startup() (called by app/main.py before the rest of the app is loaded):
  1. Look in the updates folder for *.zip. None -> return at once (the common case, very cheap).
  2. Pick the package whose from_version is the installed version; repeat until none is left,
     so several packages can be chained. Packages that are older than the installed version
     are archived to applied/; unreadable or failed ones go to failed/ with an .error.txt.
  3. Install one package: verify every checksum, compile every .py (syntax), refuse unsafe
     paths, copy every file it will touch to backups/, replace files atomically (temp file +
     rename), check the version, test-import the app in a subprocess, and restore the backup
     if ANYTHING goes wrong.
  4. If something was installed the caller restarts the app so the new code is loaded.

Never touched by any package: config.json, the workspace, models, venvs, .git, the updates folder
(see PROTECTED, plus `updates.protect` in config.json). There is NO signature check: a package can
contain code that runs at the next start, so only drop in packages you trust, exactly as you
would before running a script.

Command line (no dependencies, works even if the rest of the app is broken):
    python3 -m app.updater --check       list packages and what they would change
    python3 -m app.updater --apply       install pending packages now
    python3 -m app.updater --rollback    undo the most recent installed update
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

try:
    import fcntl  # Linux/macOS: stops two app instances installing at the same time.
except ImportError:  # pragma: no cover
    fcntl = None

from . import __app_name__
from .config import DEFAULTS, ROOT, load_config

FORMAT = 1
MAX_PACKAGE_BYTES = 50_000_000  # Refuse absurdly large packages (zip bombs).
# First path component that packages may never touch: your data and local environment.
PROTECTED = ("config.json", ".git", ".venv", "venv", "models", "workspace", "updates", "reminders", "__pycache__")
SMOKE_IMPORT = "import app.main, app.ui"  # Run in a subprocess after installing.


class UpdateError(RuntimeError):
    """An update could not be installed. The message is meant for the user."""


@dataclass
class UpdateResult:
    notice: str = ""      # One line for the UI status bar.
    restart: bool = False  # True: something was installed, restart to load the new code.
    installed: list = field(default_factory=list)  # [(from_version, to_version, file count)]


# ---- small helpers --------------------------------------------------------------------

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def version_key(version) -> tuple:
    """Sortable form of '0.0.8alpha': numbers first, then dev < alpha < beta < rc < final."""
    match = re.match(r"\s*(\d+(?:\.\d+)*)\s*([A-Za-z]*)", str(version))
    if not match:
        return ((0,), -1)
    stage = {"dev": -1, "alpha": 0, "a": 0, "beta": 1, "b": 1, "rc": 2, "": 3}
    return (tuple(int(n) for n in match.group(1).split(".")), stage.get(match.group(2).lower(), 0))


def read_version(root: Path) -> str:
    """The installed version, read from disk (not from the possibly stale imported module)."""
    text = (root / "app" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r"""__version__\s*=\s*['"]([^'"]+)['"]""", text)
    if not match:
        raise UpdateError("Cannot read __version__ from app/__init__.py.")
    return match.group(1)


def settings(config: dict) -> dict:
    return {**DEFAULTS["updates"], **(config.get("updates") or {})}


def updates_dir(cfg: dict, root: Path) -> Path:
    folder = Path(str(cfg["folder"]).strip() or "updates").expanduser()
    return folder if folder.is_absolute() else root / folder


def protected_for(cfg: dict, root: Path, folder: Path, also=()) -> tuple:
    """Everything a package may not touch: the built-in list, `protect` from the settings, and any
    custom data folders that live inside the project (the updates folder, `also` = e.g. reminders)."""
    extra = tuple(p.strip().strip("/") for p in str(cfg.get("protect") or "").split(",") if p.strip())
    inside = []
    for path in (folder, *also):
        try:
            inside.append(Path(path).resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            pass
    return PROTECTED + extra + tuple(inside)


def check_path(rel, protected: tuple) -> str:
    """A package path must be relative, stay inside the project and avoid protected places."""
    if not isinstance(rel, str) or not rel or "\\" in rel or "\0" in rel:
        raise UpdateError(f"Unsafe path in package: {rel!r}")
    path = PurePosixPath(rel)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != rel:
        # as_posix() != rel rejects "./x" and "a//b": they would dodge the protected check below.
        raise UpdateError(f"Unsafe path in package: {rel}")
    if "__pycache__" in path.parts or rel.endswith(".pyc"):
        raise UpdateError(f"Package may not contain compiled files: {rel}")
    for item in protected:
        if rel == item or rel.startswith(item.rstrip("/") + "/"):
            raise UpdateError(f"Package touches a protected path: {rel}")
    return rel


def _dest(root: Path, rel: str) -> Path:
    dest = root / rel
    if not dest.parent.resolve().is_relative_to(root.resolve()):
        raise UpdateError(f"{rel} would be written outside the project.")
    return dest


def _log(folder: Path, text: str):
    print(f"[update] {text}", file=sys.stderr)
    with contextlib.suppress(OSError):
        with open(folder / "update.log", "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")


def _write_atomic(dest: Path, data: bytes, mode: int):
    """Write via a temp file in the same folder, then rename. A running script (assistant.sh!)
    keeps reading its old copy undisturbed, and a crash never leaves a half-written file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(f".{dest.name}.viva_new")
    temp.write_bytes(data)
    os.chmod(temp, mode)
    os.replace(temp, dest)


def _move(path: Path, folder: Path, sub: str, error: str = ""):
    target_dir = folder / sub
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    if target.exists():
        target = target_dir / f"{time.strftime('%Y%m%d-%H%M%S')}_{path.name}"
    shutil.move(str(path), str(target))
    if error:
        target.with_name(target.name + ".error.txt").write_text(error + "\n", encoding="utf-8")


@contextlib.contextmanager
def _lock(folder: Path):
    handle = open(folder / ".lock", "w")
    try:
        got = True
        if fcntl:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                got = False
        yield got
    finally:
        handle.close()  # Closing releases the lock.


# ---- packages -------------------------------------------------------------------------

@dataclass
class Package:
    path: Path
    manifest: dict
    contents: dict = field(default_factory=dict)  # {relative path: bytes}, filled by load_package

    @property
    def from_version(self): return self.manifest["from_version"]
    @property
    def to_version(self): return self.manifest["to_version"]
    @property
    def files(self): return self.manifest["files"]
    @property
    def deletes(self): return self.manifest["delete"]


def read_manifest(path: Path) -> dict:
    """Cheap structural check of a package (does not read its files)."""
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise UpdateError(f"Not a readable update package ({exc}).")
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise UpdateError("Unsupported package format.")
    if manifest.get("app") != __app_name__:
        raise UpdateError(f"Package is for '{manifest.get('app')}', not {__app_name__}.")
    for key in ("from_version", "to_version"):
        if not isinstance(manifest.get(key), str) or not manifest[key]:
            raise UpdateError(f"Package manifest has no {key}.")
    manifest.setdefault("files", [])
    manifest.setdefault("delete", [])
    if not all(isinstance(e, dict) and isinstance(e.get("path"), str)
               for e in manifest["files"] + manifest["delete"]):
        raise UpdateError("Package manifest is malformed.")
    return manifest


def load_package(path: Path, protected: tuple) -> Package:
    """Fully verify a package: safe paths, every file present, every SHA-256 matching."""
    package = Package(path, read_manifest(path))
    for entry in package.files + package.deletes:
        check_path(entry["path"], protected)
    for entry in package.files:
        if not re.fullmatch(r"[0-7]{3,4}", str(entry.get("mode", "644"))):
            raise UpdateError(f"Bad file mode for {entry['path']}.")
    with zipfile.ZipFile(path) as archive:
        total = 0
        for entry in package.files:
            try:
                info = archive.getinfo("files/" + entry["path"])
            except KeyError:
                raise UpdateError(f"Package is missing {entry['path']}.")
            total += info.file_size
            if total > MAX_PACKAGE_BYTES:
                raise UpdateError("Package is too large.")
            data = archive.read(info)
            if sha256(data) != entry.get("sha256"):
                raise UpdateError(f"Checksum mismatch for {entry['path']} (damaged package?).")
            package.contents[entry["path"]] = data
    return package


# ---- installing -----------------------------------------------------------------------

def _smoke_test(root: Path):
    """Start a fresh interpreter and import the app: catches errors a syntax check cannot."""
    try:
        done = subprocess.run([sys.executable, "-c", SMOKE_IMPORT], cwd=root, capture_output=True,
                              text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"could not test-start the updated app ({exc})")
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise UpdateError(f"the updated app does not start ({last})")


def _file_hash(path: Path):
    if path.is_dir():
        raise UpdateError(f"Expected a file but found a folder: {path.name}")
    return sha256(path.read_bytes()) if path.is_file() else None


def _restore(backup: Path, root: Path):
    """Put back every file recorded in `backup` (and remove files the update had created)."""
    record = json.loads((backup / "backup.json").read_text(encoding="utf-8"))
    for entry in record["files"]:
        dest = root / entry["path"]
        if entry["existed"]:
            _write_atomic(dest, (backup / "files" / entry["path"]).read_bytes(), int(entry["mode"], 8))
        else:
            dest.unlink(missing_ok=True)


def install(package: Package, root: Path, cfg: dict, folder: Path) -> list:
    """Install one verified package. Returns the files that had been modified locally.
    Raises UpdateError (after restoring everything) if it cannot be installed."""
    for path, data in package.contents.items():  # Syntax check before anything is touched.
        if path.endswith(".py"):
            try:
                compile(data, path, "exec")
            except SyntaxError as exc:
                raise UpdateError(f"{path} has a syntax error (line {exc.lineno}).")

    # Local edits: the file on disk is neither what the package expects nor what it installs.
    modified = []
    for entry in package.files + package.deletes:
        have = _file_hash(_dest(root, entry["path"]))
        if have not in (entry.get("old_sha256"), entry.get("sha256")):
            modified.append(entry["path"])
    if modified and cfg["on_modified"] == "skip":
        raise UpdateError("These files differ from the version this update was made for: "
                          + ", ".join(modified[:5]) + (" …" if len(modified) > 5 else "")
                          + ". Nothing was changed. Set updates.on_modified to 'overwrite' to force it.")

    backup = folder / "backups" / f"{time.strftime('%Y%m%d-%H%M%S')}_{package.from_version}_to_{package.to_version}"
    record = []
    for path in sorted(package.contents) + [e["path"] for e in package.deletes]:
        dest = _dest(root, path)
        existed = dest.is_file()
        mode = oct(stat.S_IMODE(dest.stat().st_mode))[2:] if existed else "644"
        if existed:
            (backup / "files" / path).parent.mkdir(parents=True, exist_ok=True)
            (backup / "files" / path).write_bytes(dest.read_bytes())
        record.append({"path": path, "existed": existed, "mode": mode})
    backup.mkdir(parents=True, exist_ok=True)
    (backup / "backup.json").write_text(json.dumps(
        {"from": package.from_version, "to": package.to_version, "package": package.path.name,
         "modified": modified, "files": record}, indent=2), encoding="utf-8")

    try:
        for entry in package.files:
            dest = root / entry["path"]
            if _file_hash(dest) != entry["sha256"]:  # Identical files are left alone.
                _write_atomic(dest, package.contents[entry["path"]], int(entry.get("mode", "644"), 8))
        for entry in package.deletes:
            (root / entry["path"]).unlink(missing_ok=True)
        if read_version(root) != package.to_version:
            raise UpdateError(f"the package installed, but app/__init__.py says "
                              f"{read_version(root)}, not {package.to_version}")
        if cfg["verify_import"]:
            _smoke_test(root)
    except Exception as exc:
        _restore(backup, root)
        shutil.rmtree(backup, ignore_errors=True)
        raise UpdateError(f"{exc} (rolled back)" if isinstance(exc, UpdateError)
                          else f"{type(exc).__name__}: {exc} (rolled back)")
    keep = max(1, int(cfg["keep_backups"]))
    for old in sorted(p for p in (folder / "backups").iterdir() if p.is_dir())[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
    return modified


def rollback(config: dict, root: Path = ROOT) -> str:
    """Undo the most recent installed update. Returns a message for the user."""
    cfg = settings(config)
    folder = updates_dir(cfg, root)
    backups = sorted(p for p in (folder / "backups").glob("*") if (p / "backup.json").is_file()
                     and not (p / "rolled_back").exists())
    if not backups:
        return "Nothing to roll back."
    latest = backups[-1]
    _restore(latest, root)
    (latest / "rolled_back").write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    message = f"Rolled back to {read_version(root)} (backup {latest.name})."
    _log(folder, message)
    return message


# ---- startup --------------------------------------------------------------------------

def _scan(folder: Path):
    """Package files waiting in the folder -> ([(path, manifest)], [(path, error)])."""
    good, bad = [], []
    for path in sorted(folder.glob("*.zip")):
        try:
            good.append((path, read_manifest(path)))
        except UpdateError as exc:
            bad.append((path, str(exc)))
    return good, bad


def apply_pending(config: dict, root: Path = ROOT) -> UpdateResult:
    """Install every applicable package in the updates folder, in order."""
    result, cfg = UpdateResult(), settings(config)
    folder = updates_dir(cfg, root)
    folder.mkdir(parents=True, exist_ok=True)
    reminders_folder = Path(str((config.get("reminders") or {}).get("folder") or "reminders"))
    protected = protected_for(cfg, root, folder, also=(reminders_folder if reminders_folder.is_absolute()
                                                       else root / reminders_folder,))
    messages, modified_total = [], 0
    with _lock(folder) as got:
        if not got:
            _log(folder, "another instance is checking for updates; skipped")
            return result
        while True:
            good, bad = _scan(folder)
            for path, error in bad:
                _log(folder, f"{path.name}: {error}")
                _move(path, folder, "failed", error)
                messages.append(f"{path.name} rejected")
            current = read_version(root)
            for path, manifest in good:  # Already installed or superseded: archive it.
                if version_key(manifest["to_version"]) <= version_key(current):
                    _log(folder, f"{path.name}: already at {current}; archived")
                    _move(path, folder, "applied")
            ready = [(p, m) for p, m in good if m["from_version"] == current
                     and version_key(m["to_version"]) > version_key(current)]
            if not ready:
                waiting = [m for p, m in good if version_key(m["to_version"]) > version_key(current)
                           and m["from_version"] != current]
                if waiting:
                    messages.append(f"update {waiting[0]['to_version']} needs {waiting[0]['from_version']}")
                break
            path, manifest = max(ready, key=lambda item: version_key(item[1]["to_version"]))
            try:
                package = load_package(path, protected)
                modified = install(package, root, cfg, folder)
            except UpdateError as exc:
                _log(folder, f"{path.name}: FAILED: {exc}")
                _move(path, folder, "failed", str(exc))
                messages.append(f"update {manifest['to_version']} failed: {exc}")
                break
            _move(path, folder, "applied")
            modified_total += len(modified)
            result.installed.append((package.from_version, package.to_version, len(package.contents)))
            note = f" ({package.manifest['notes']})" if package.manifest.get("notes") else ""
            _log(folder, f"installed {package.from_version} -> {package.to_version}: "
                         f"{len(package.contents)} files, {len(package.deletes)} removed{note}")
            if modified:
                _log(folder, f"locally modified files were overwritten (originals in backups/): "
                             + ", ".join(modified))
        if result.installed:
            first, last = result.installed[0][0], result.installed[-1][1]
            text = f"Updated {first} → {last} ({sum(n for _, _, n in result.installed)} files"
            text += f", {modified_total} local edits backed up)" if modified_total else ")"
            messages.insert(0, text)
            result.restart = True
    result.notice = " · ".join(messages)
    return result


def startup(config: dict, root: Path = ROOT) -> UpdateResult:
    """Called by main() before the app loads. Never raises: a broken update must not stop the app."""
    result = UpdateResult()
    try:
        cfg = settings(config)
        if not cfg["enabled"]:
            return result
        folder = updates_dir(cfg, root)
        notice_file = folder / "notice.txt"
        result = apply_pending(config, root)
        if result.restart:  # The restarted process shows the message.
            notice_file.write_text(result.notice, encoding="utf-8")
        else:
            with contextlib.suppress(OSError):
                text = notice_file.read_text(encoding="utf-8").strip()
                notice_file.unlink()
                result.notice = " · ".join(t for t in (text, result.notice) if t)
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see docstring
        print(f"[update] check failed: {exc}", file=sys.stderr)
        result = UpdateResult(notice=f"Update check failed: {exc}")
    return result


# ---- command line ---------------------------------------------------------------------

def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    config = load_config()
    if "--rollback" in argv:
        print(rollback(config))
        return 0
    if "--check" in argv:
        cfg = settings(config)
        folder = updates_dir(cfg, ROOT)
        good, bad = _scan(folder) if folder.is_dir() else ([], [])
        print(f"Installed: {read_version(ROOT)}   Folder: {folder}")
        for path, manifest in good:
            print(f"  {path.name}: {manifest['from_version']} -> {manifest['to_version']}, "
                  f"{len(manifest['files'])} files, {len(manifest['delete'])} removed"
                  + (f"  [{manifest['notes']}]" if manifest.get("notes") else ""))
        for path, error in bad:
            print(f"  {path.name}: INVALID: {error}")
        if not good and not bad:
            print("  No update packages waiting.")
        return 0
    if "--apply" in argv:
        result = apply_pending(config)
        print(result.notice or "Nothing to install.")
        return 0
    print(__doc__.split("Command line", 1)[1].strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
