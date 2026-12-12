"""Update packages: building (make_update.py) and installing (app/updater.py)."""
import json, shutil, tempfile, unittest, zipfile
from pathlib import Path
from unittest import mock

import make_update
from app import updater

CFG = {"updates": {"verify_import": False}}


def write_tree(root: Path, version: str, files: dict, executable=()):
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "__init__.py").write_text(f'__app_name__ = "VivaAI"\n__version__ = "{version}"\n')
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
        (root / rel).chmod(0o755 if rel in executable else 0o644)


def snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in sorted(root.rglob("*")) if p.is_file() and "updates" not in p.relative_to(root).parts}


def craft(path: Path, files: dict, frm="0.1.0", to="0.2.0", bad_hash=False, **override):
    """A hand-made package, for testing what make_update.py would never produce."""
    entries = [{"path": p, "sha256": "0" * 64 if bad_hash else updater.sha256(d), "mode": "644",
                "old_sha256": None} for p, d in files.items()]
    manifest = {"format": 1, "app": "VivaAI", "from_version": frm, "to_version": to, "notes": "",
                "files": entries, "delete": []} | override
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for p, d in files.items():
            archive.writestr("files/" + p, d)


class UpdaterBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # A -> B: one file changed, one added, one removed, a script that must stay executable.
        self.A, self.B, self.C = (self.tmp / n for n in "ABC")
        write_tree(self.A, "0.1.0", {"app/a.py": "x = 1\n", "old.txt": "old\n", "run.sh": "#!/bin/sh\n"}, ["run.sh"])
        write_tree(self.B, "0.2.0", {"app/a.py": "x = 2\n", "app/new.py": "y = 1\n", "run.sh": "#!/bin/sh\necho b\n"}, ["run.sh"])
        write_tree(self.C, "0.3.0", {"app/a.py": "x = 3\n", "app/new.py": "y = 1\n", "run.sh": "#!/bin/sh\necho b\n"}, ["run.sh"])
        for tree in (self.A, self.B):  # Private data differs between the trees but must never be packaged.
            (tree / "config.json").write_text(tree.name)
        self.proj = self.tmp / "proj"
        shutil.copytree(self.A, self.proj)
        (self.proj / "workspace").mkdir()
        (self.proj / "workspace" / "note.txt").write_text("mine")
        self.updates = self.proj / "updates"
        self.updates.mkdir()
        self.before = snapshot(self.proj)

    def package(self, old, new, name):
        return make_update.build_update(old, new, self.tmp / name, "test notes")

    def drop(self, zip_path):
        shutil.copy(zip_path, self.updates / zip_path.name)

    def run_startup(self, cfg=CFG):
        return updater.startup(cfg, root=self.proj)


class InstallTests(UpdaterBase):
    def test_install_replaces_adds_removes_archives_and_keeps_private_data(self):
        pkg = self.package(self.A, self.B, "ab.zip")
        with zipfile.ZipFile(pkg) as z:  # Only real changes are packaged; private data never is.
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual([e["path"] for e in manifest["files"]], ["app/__init__.py", "app/a.py", "app/new.py", "run.sh"])
            self.assertEqual([e["path"] for e in manifest["delete"]], ["old.txt"])
            self.assertFalse(any("config.json" in n or "workspace" in n for n in z.namelist()))
        self.drop(pkg)
        result = self.run_startup()
        self.assertTrue(result.restart)
        self.assertIn("0.1.0 → 0.2.0", result.notice)
        after = snapshot(self.proj)
        self.assertEqual(after["app/a.py"][0], b"x = 2\n")
        self.assertIn("app/new.py", after); self.assertNotIn("old.txt", after)
        self.assertEqual(after["run.sh"][1], 0o755)                                      # exec bit kept
        self.assertEqual((after["config.json"], after["workspace/note.txt"]), (self.before["config.json"], self.before["workspace/note.txt"]))
        self.assertTrue((self.updates / "applied" / "ab.zip").exists())
        self.assertFalse((self.updates / "ab.zip").exists())
        self.assertEqual(len(list((self.updates / "backups").iterdir())), 1)
        again = self.run_startup()                                                       # the restarted process:
        self.assertFalse(again.restart); self.assertIn("0.1.0 → 0.2.0", again.notice)    # shows the message once
        self.assertEqual(self.run_startup().notice, "")                                  # and then never again

    def test_chain_in_order_stale_archived_and_unreachable_left_waiting(self):
        self.drop(self.package(self.B, self.C, "bc.zip")); self.drop(self.package(self.A, self.B, "ab.zip"))
        result = self.run_startup()
        self.assertEqual([(a, b) for a, b, _ in result.installed], [("0.1.0", "0.2.0"), ("0.2.0", "0.3.0")])
        self.assertEqual(updater.read_version(self.proj), "0.3.0")
        self.assertEqual(snapshot(self.proj)["app/a.py"][0], b"x = 3\n")
        self.drop(self.tmp / "ab.zip")                                                   # an old package dropped again
        far = self.tmp / "far"; write_tree(far, "0.9.0", {}); far2 = self.tmp / "far2"; write_tree(far2, "1.0.0", {"z.py": "1\n"})
        self.drop(self.package(far, far2, "far.zip"))                                    # needs 0.9.0
        result = self.run_startup()
        self.assertFalse(result.restart); self.assertIn("needs 0.9.0", result.notice)
        self.assertTrue((self.updates / "far.zip").exists())                             # waits, untouched
        self.assertEqual(len(list((self.updates / "applied").glob("*ab.zip"))), 2)       # stale one archived

    def test_local_edits_overwrite_keeps_backup_and_skip_refuses(self):
        pkg = self.package(self.A, self.B, "ab.zip")
        (self.proj / "app" / "a.py").write_text("my own edit\n")
        edited = snapshot(self.proj)
        shutil.copytree(self.proj, self.tmp / "proj2")
        self.drop(pkg)
        refused = self.run_startup({"updates": {"verify_import": False, "on_modified": "skip"}})
        self.assertFalse(refused.restart); self.assertEqual(snapshot(self.proj), edited)
        self.assertIn("app/a.py", (self.updates / "failed" / "ab.zip.error.txt").read_text())
        self.proj = self.tmp / "proj2"; self.updates = self.proj / "updates"; self.updates.mkdir(exist_ok=True)
        self.drop(pkg)
        result = self.run_startup()                                                      # default policy: overwrite
        self.assertTrue(result.restart); self.assertIn("1 local edits backed up", result.notice)
        saved = next((self.updates / "backups").iterdir()) / "files" / "app" / "a.py"
        self.assertEqual(saved.read_text(), "my own edit\n")                             # their version is recoverable

    def test_manual_rollback_restores_everything_once(self):
        self.drop(self.package(self.A, self.B, "ab.zip")); self.run_startup()
        self.assertIn("0.1.0", updater.rollback(CFG, root=self.proj))
        self.assertEqual(snapshot(self.proj), self.before)                               # removed file back, new file gone
        self.assertEqual(updater.rollback(CFG, root=self.proj), "Nothing to roll back.")


class SafetyTests(UpdaterBase):
    def test_bad_packages_are_rejected_and_change_nothing(self):
        ok = b"x = 5\n"
        cases = {
            "traversal": dict(files={"../evil.py": ok}),
            "protected": dict(files={"config.json": b"{}"}),
            "dot-slash bypass": dict(files={"./config.json": b"{}"}),
            "absolute": dict(files={"/etc/evil": ok}),
            "inside workspace": dict(files={"workspace/x.txt": ok}),
            "bad checksum": dict(files={"app/a.py": ok}, bad_hash=True),
            "syntax error": dict(files={"app/a.py": b"def (:\n"}),
            "other app": dict(files={"app/a.py": ok}, app="SomethingElse"),
            "wrong version inside": dict(files={"app/__init__.py": b'__version__ = "0.5.0"\n'}),
            "not a zip": None,
        }
        for name, spec in cases.items():
            with self.subTest(name):
                zip_path = self.updates / "bad.zip"
                zip_path.unlink(missing_ok=True)
                if spec is None:
                    zip_path.write_bytes(b"this is not a zip")
                else:
                    craft(zip_path, **spec)
                result = self.run_startup()
                self.assertFalse(result.restart)
                self.assertEqual(snapshot(self.proj), self.before)
                self.assertTrue((self.updates / "failed" / "bad.zip.error.txt").exists())
                self.assertFalse(zip_path.exists())
                shutil.rmtree(self.updates / "failed")

    def test_failed_test_start_rolls_back(self):
        self.drop(self.package(self.A, self.B, "ab.zip"))
        with mock.patch.object(updater, "_smoke_test", side_effect=updater.UpdateError("boom")):
            result = self.run_startup({"updates": {"verify_import": True}})
        self.assertFalse(result.restart); self.assertIn("rolled back", result.notice)
        self.assertEqual(snapshot(self.proj), self.before)
        self.assertTrue((self.updates / "failed" / "ab.zip").exists())

    def test_disabled_and_empty_are_noops_and_equal_versions_cannot_be_packaged(self):
        shutil.rmtree(self.updates)
        self.assertEqual(self.run_startup({"updates": {"enabled": False}}).notice, "")
        self.assertFalse(self.updates.exists())                                          # not even created
        self.assertFalse(self.run_startup().restart)                                     # empty folder
        with self.assertRaises(SystemExit): make_update.build_update(self.A, self.A, self.tmp / "x.zip")


if __name__ == "__main__":
    unittest.main()
