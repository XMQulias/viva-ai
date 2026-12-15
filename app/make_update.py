#!/usr/bin/env python3
"""Build an update package (see app/updater.py) from two versions of the project.

    python3 make_update.py OLD NEW [-m "what changed"] [-o out.zip]

OLD and NEW are project folders or zip files of the whole project (a single top-level folder
inside a zip is ignored). The package holds every file that is new or different in NEW, and
lists files that exist only in OLD for removal. Your private data (config.json, workspace,
models, venvs, updates, caches, .git) is never included. NEW's version in app/__init__.py
must differ from OLD's, because the version is how installs are ordered.

Drop the resulting zip into the `updates` folder; it is installed the next time the app starts.
"""
from __future__ import annotations

import argparse
import json
import re
import stat
import sys
import time
import zipfile
from pathlib import Path

from app import __app_name__
from app.updater import FORMAT, PROTECTED, UpdateError, check_path, sha256

IGNORED_NAMES = {".DS_Store", ".idea", ".vscode", "backups"}


def _skip(rel: str) -> bool:
    parts = rel.split("/")
    return (any(rel == p or rel.startswith(p + "/") for p in PROTECTED)
            or "__pycache__" in parts or rel.endswith(".pyc") or bool(IGNORED_NAMES & set(parts)))


def read_tree(source: Path) -> dict:
    """{relative path: (bytes, mode string)} for a project folder or zip."""
    files = {}
    if source.is_dir():
        for path in sorted(source.rglob("*")):
            if path.is_file() and not path.is_symlink():
                rel = path.relative_to(source).as_posix()
                if not _skip(rel):
                    executable = bool(path.stat().st_mode & stat.S_IXUSR)
                    files[rel] = (path.read_bytes(), "755" if executable else "644")
        return files
    with zipfile.ZipFile(source) as archive:
        names = [i.filename for i in archive.infolist() if not i.is_dir()]
        tops = {n.split("/", 1)[0] for n in names}
        strip = len(tops) == 1 and all("/" in n for n in names)  # One wrapper folder: drop it.
        for info in archive.infolist():
            if info.is_dir():
                continue
            rel = info.filename.split("/", 1)[1] if strip else info.filename
            if not _skip(rel):
                executable = bool((info.external_attr >> 16) & stat.S_IXUSR)
                files[rel] = (archive.read(info), "755" if executable else "644")
    return files


def version_of(tree: dict) -> str:
    try:
        text = tree["app/__init__.py"][0].decode("utf-8")
    except KeyError:
        raise SystemExit("app/__init__.py not found: is this a VivaAI project?")
    match = re.search(r"""__version__\s*=\s*['"]([^'"]+)['"]""", text)
    if not match:
        raise SystemExit("No __version__ in app/__init__.py.")
    return match.group(1)


def build_update(old: Path, new: Path, out: Path | None = None, notes: str = "") -> Path:
    old_tree, new_tree = read_tree(Path(old)), read_tree(Path(new))
    from_v, to_v = version_of(old_tree), version_of(new_tree)
    if from_v == to_v:
        raise SystemExit(f"Both versions are {from_v}: bump __version__ in app/__init__.py first.")
    changed = [p for p in sorted(new_tree) if p not in old_tree or old_tree[p] != new_tree[p]]
    removed = [p for p in sorted(old_tree) if p not in new_tree]
    if not changed and not removed:
        raise SystemExit("No differences between the two versions.")
    manifest = {
        "format": FORMAT, "app": __app_name__, "from_version": from_v, "to_version": to_v,
        "notes": notes, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": [{"path": p, "sha256": sha256(new_tree[p][0]), "mode": new_tree[p][1],
                   "old_sha256": sha256(old_tree[p][0]) if p in old_tree else None} for p in changed],
        "delete": [{"path": p, "old_sha256": sha256(old_tree[p][0])} for p in removed],
    }
    for entry in manifest["files"] + manifest["delete"]:
        check_path(entry["path"], PROTECTED)  # Fail here, not on the user's machine.
    out = Path(out or f"{__app_name__}_update_{from_v}_to_{to_v}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        for path in changed:
            archive.writestr("files/" + path, new_tree[path][0])
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build an update package from two project versions.")
    parser.add_argument("old", type=Path, help="previous version: folder or zip")
    parser.add_argument("new", type=Path, help="new version: folder or zip")
    parser.add_argument("-m", "--notes", default="", help="short description of the changes")
    parser.add_argument("-o", "--out", type=Path, help="output zip (default: <app>_update_<from>_to_<to>.zip)")
    args = parser.parse_args(argv)
    try:
        out = build_update(args.old, args.new, args.out, args.notes)
    except UpdateError as exc:
        sys.exit(f"Error: {exc}")
    with zipfile.ZipFile(out) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    print(f"{out}: {manifest['from_version']} -> {manifest['to_version']}, "
          f"{len(manifest['files'])} files, {len(manifest['delete'])} removed, "
          f"{out.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
