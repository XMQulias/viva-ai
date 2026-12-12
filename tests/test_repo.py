"""Guards for what gets published: the shipped example config must be free of personal data."""
import json, unittest
from pathlib import Path

from app import __version__
from app.config import DEFAULTS, ROOT


class RepoHygieneTests(unittest.TestCase):
    def test_example_config_matches_defaults_and_is_blank(self):
        example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example, DEFAULTS)                 # Regenerate it if you change DEFAULTS.
        self.assertEqual(set(example["models"].values()), {""})   # No model IDs
        self.assertEqual(example["lm_studio"]["api_token"], "")   # No token
        self.assertEqual(example["prompts"]["runner_system"], "")  # No persona

    def test_personal_config_is_git_ignored_and_absent(self):
        self.assertIn("config.json", (ROOT / ".gitignore").read_text().splitlines())

    def test_workspace_folder_is_git_ignored(self):
        self.assertIn("/workspace/", (ROOT / ".gitignore").read_text().splitlines())

    def test_nutshell_lists_every_script(self):
        text = (ROOT / "NUTSHELL.txt").read_text(encoding="utf-8")
        scripts = [p.relative_to(ROOT).as_posix() for folder in ("app", "tests")
                   for p in (ROOT / folder).rglob("*.py") if p.name != "__init__.py" or folder == "app"]
        scripts += [p.name for p in ROOT.glob("*.py")]  # e.g. make_update.py
        self.assertEqual([s for s in scripts if s not in text], [])   # Add new scripts to NUTSHELL.txt.

    def test_version(self):
        self.assertEqual(__version__, "0.0.8alpha")

if __name__ == "__main__":
    unittest.main()
