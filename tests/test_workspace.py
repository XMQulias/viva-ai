import os, shutil, tempfile, unittest
from pathlib import Path

from app.orchestrator import Orchestrator
from app.tools import ToolRegistry
from app.tools.base import ToolError
from app.tools import workspace as ws
from tests.test_core import FakeClient
from tests.test_tools import FakeTool, call, tools_cfg

DELEGATE = '{"action":"delegate","target":"basic"}'


class Sandbox(unittest.TestCase):
    """Gives each test a throwaway workspace folder plus an 'outside' folder to try to reach."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "workspace"
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("TOP SECRET")
        self.settings = dict(ws.OpenWorkspace.defaults, folder=str(self.root))

    def run_tool(self, tool, **args):
        return tool.run(args, self.settings)


class PathSafetyTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.root.mkdir()
        self.r = self.root.resolve()

    def test_inside_paths_resolve(self):
        for raw in ("a.txt", "./a.txt", "/a.txt", "workspace/a.txt", str(self.r / "a.txt"), "x/../a.txt"):
            self.assertEqual(ws.resolve(self.r, raw), self.r / "a.txt", raw)
        self.assertEqual(ws.resolve(self.r, ""), self.r)

    def test_escapes_are_refused(self):
        (self.r / "link").symlink_to(self.outside, target_is_directory=True)
        (self.r / "file_link").symlink_to(self.outside / "secret.txt")
        for raw in ("../outside/secret.txt", "a/../../outside/secret.txt", "link/secret.txt",
                    "file_link", "..", "../.."):
            with self.assertRaises(ToolError, msg=raw):
                ws.resolve(self.r, raw)

    def test_absolute_path_outside_is_treated_as_relative_not_followed(self):
        target = ws.resolve(self.r, str(self.outside / "secret.txt"))
        self.assertTrue(target.is_relative_to(self.r))      # lands inside the workspace, harmless

    def test_real_subfolder_named_like_the_workspace_is_not_stripped(self):
        (self.r / "workspace").mkdir()
        self.assertEqual(ws.resolve(self.r, "workspace/a.txt"), self.r / "workspace" / "a.txt")

    def test_symlink_cannot_be_used_to_read_write_or_delete_outside(self):
        (self.r / "file_link").symlink_to(self.outside / "secret.txt")
        for tool, args in ((ws.ReadFile(), {"path": "file_link"}),
                           (ws.WriteFile(), {"path": "file_link", "content": "pwned"}),
                           (ws.DeleteFile(), {"path": "file_link"})):
            with self.assertRaises(ToolError):
                tool.run(args, self.settings)
        self.assertEqual((self.outside / "secret.txt").read_text(), "TOP SECRET")

    def test_unsafe_folder_settings_refused(self):
        for folder in ("/", str(Path.home())):
            with self.assertRaises(ToolError, msg=folder):
                ws.workspace_root(dict(self.settings, folder=folder))

    def test_relative_folder_setting_is_inside_the_project(self):
        name = "_test_ws_" + os.urandom(3).hex()
        root = ws.workspace_root(dict(self.settings, folder=name))
        try:
            self.assertEqual(root, (ws.ROOT / name).resolve())
        finally:
            root.rmdir()


class FileToolTests(Sandbox):
    def test_write_read_roundtrip_creates_folders_and_reports(self):
        w, r = ws.WriteFile(), ws.ReadFile()
        self.assertTrue(self.run_tool(w, path="notes/todo.md", content="hello").startswith("Created notes/todo.md"))
        self.assertEqual(self.run_tool(r, path="notes/todo.md"), "hello")
        self.assertTrue(self.run_tool(w, path="notes/todo.md", content="bye").startswith("Replaced notes/todo.md"))
        self.assertEqual((self.root / "notes" / "todo.md").read_text(), "bye")

    def test_append_including_string_booleans(self):
        w = ws.WriteFile()
        self.run_tool(w, path="a.txt", content="one\n")
        self.assertIn("Appended", self.run_tool(w, path="a.txt", content="two\n", append=True))
        self.run_tool(w, path="a.txt", content="three\n", append="true")
        self.assertEqual((self.root / "a.txt").read_text(), "one\ntwo\nthree\n")

    def test_write_validation(self):
        w = ws.WriteFile()
        for args in ({"content": "x"}, {"path": "a.txt"}, {"path": "", "content": "x"}):
            with self.assertRaises(ToolError): w.run(args, self.settings)
        with self.assertRaises(ToolError):
            self.run_tool(w, path="big.txt", content="x" * (256 * 1024 + 1))
        self.assertFalse((self.root / "big.txt").exists())
        (self.root / "dir").mkdir(exist_ok=True)
        with self.assertRaises(ToolError): self.run_tool(w, path="dir", content="x")
        (self.root / "f").write_text("x")
        with self.assertRaises(ToolError): self.run_tool(w, path="f/child.txt", content="x")  # parent is a file

    def test_read_paging_and_errors(self):
        text = "".join(f"line {i:03d} " + "." * 40 + "\n" for i in range(60))   # ~3.2 KB of lines
        (self.root / "long.txt").parent.mkdir(exist_ok=True)
        (self.root / "long.txt").write_text(text)
        self.settings["max_read_chars"] = 1000
        r = ws.ReadFile()
        first = self.run_tool(r, path="long.txt")
        self.assertTrue(first.startswith("[long.txt: characters 0-"))
        self.assertIn("start=", first)
        end = int(first.split("start=")[1].split(" ")[0].split("]")[0])
        self.assertEqual(text[end - 1], "\n")                     # page ends on a line boundary
        self.assertTrue(text[end:].startswith("line "))           # and the next one starts on a line
        rebuilt, start = "", 0
        while True:
            out = self.run_tool(r, path="long.txt", start=start)
            body = out.split("\n", 1)[1]
            rebuilt += body
            if "start=" not in out.split("\n", 1)[0]:
                break
            start = int(out.split("start=")[1].split("]")[0].split(" ")[0])
        self.assertEqual(rebuilt, text)
        with self.assertRaises(ToolError): self.run_tool(r, path="long.txt", start=10_000)
        with self.assertRaises(ToolError): self.run_tool(r, path="missing.txt")
        with self.assertRaises(ToolError): self.run_tool(r, path="")
        (self.root / "empty.txt").write_text("")
        self.assertIn("empty", self.run_tool(r, path="empty.txt"))

    def test_read_refuses_binary_and_huge(self):
        self.root.mkdir(exist_ok=True)
        (self.root / "img.bin").write_bytes(b"\x89PNG\r\n\x00\x00data")
        with self.assertRaises(ToolError): self.run_tool(ws.ReadFile(), path="img.bin")
        with open(self.root / "huge.txt", "wb") as f: f.truncate(ws.MAX_READ_FILE_BYTES + 1)
        with self.assertRaises(ToolError): self.run_tool(ws.ReadFile(), path="huge.txt")

    def test_list_files_recursive_and_capped(self):
        w, l = ws.WriteFile(), ws.ListFiles()
        self.assertEqual(self.run_tool(l), "(empty)")
        for name in ("b.txt", "a/inner.txt", "a/deep/x.txt"):
            self.run_tool(w, path=name, content="hi")
        out = self.run_tool(l).splitlines()
        self.assertEqual(out, ["a/", "b.txt (2 B)", "a/deep/", "a/inner.txt (2 B)", "a/deep/x.txt (2 B)"])
        self.assertEqual(self.run_tool(l, path="a/deep"), "a/deep/x.txt (2 B)")
        self.settings["max_list"] = 2
        capped = self.run_tool(l).splitlines()
        self.assertEqual(len(capped), 3); self.assertIn("more not shown", capped[-1])
        with self.assertRaises(ToolError): self.run_tool(l, path="b.txt")
        with self.assertRaises(ToolError): self.run_tool(l, path="nope")

    def test_delete(self):
        w, d = ws.WriteFile(), ws.DeleteFile()
        self.run_tool(w, path="a/b.txt", content="x")
        with self.assertRaises(ToolError): self.run_tool(d, path="a")         # not empty
        self.assertEqual(self.run_tool(d, path="a/b.txt"), "Deleted a/b.txt.")
        self.assertEqual(self.run_tool(d, path="a"), "Deleted a.")
        for bad in ("a", "", ".", "/"):
            with self.assertRaises(ToolError, msg=repr(bad)): self.run_tool(d, path=bad)
        self.assertTrue(self.root.exists())

    def test_gateway_note_lists_files(self):
        self.run_tool(ws.WriteFile(), path="notes.md", content="hello")
        note = self.run_tool(ws.OpenWorkspace())
        self.assertIn("notes.md (5 B)", note); self.assertIn("relative", note)
        shutil.rmtree(self.root)
        self.assertIn("(empty)", self.run_tool(ws.OpenWorkspace()))             # re-created on demand


class RegistryGroupTests(Sandbox):
    def reg(self, **overrides):
        cfg = tools_cfg(settings={"open_workspace": {"folder": str(self.root)}}, **overrides)
        return ToolRegistry(cfg)

    def test_file_tools_hidden_until_unlocked_and_gateway_hidden_after(self):
        reg = self.reg()
        names = lambda unlocked=(): {s["function"]["name"] for s in reg.specs_for("basic", frozenset(unlocked))}
        self.assertIn("open_workspace", names())
        for hidden in ("write_file", "read_file", "list_files", "delete_file"):
            self.assertNotIn(hidden, names())
        self.assertEqual(names({"workspace"}) & {"open_workspace"}, set())
        self.assertLessEqual({"write_file", "read_file", "list_files", "delete_file"}, names({"workspace"}))

    def test_access_follows_the_gateway(self):
        reg = self.reg()
        self.assertTrue(reg.allowed("basic", "write_file") and reg.allowed("deep", "read_file"))
        self.assertFalse(reg.allowed("runner", "write_file"))
        reg = self.reg(access={"open_workspace": {"runner": True, "deep": False}})
        self.assertTrue(reg.allowed("runner", "write_file"))
        self.assertFalse(reg.allowed("deep", "write_file") or reg.allowed("deep", "open_workspace"))
        self.assertEqual({t.name for t in reg.configurable()} & {"write_file", "read_file"}, set())
        self.assertIn("open_workspace", {t.name for t in reg.configurable()})

    def test_members_share_gateway_settings(self):
        reg = self.reg()
        self.assertEqual(reg.settings_for(reg.tools["write_file"]), reg.settings_for(reg.tools["open_workspace"]))
        self.assertEqual(reg.settings_for(reg.tools["write_file"])["folder"], str(self.root))

    def test_locked_tool_call_is_refused_with_instruction(self):
        reg = self.reg()
        out = reg.run("write_file", {"path": "a.txt", "content": "x"}, "basic")
        self.assertIn("locked", out); self.assertIn("open_workspace", out)
        self.assertFalse((self.root / "a.txt").exists())
        self.assertIn("created", reg.run("write_file", {"path": "a.txt", "content": "x"}, "basic",
                                          frozenset({"workspace"})).lower())

    def test_unlock_reports_group_note_or_error(self):
        reg = self.reg()
        group, note = reg.unlock("open_workspace", {}, "basic")
        self.assertEqual(group, "workspace"); self.assertIn("Workspace is open", note)
        self.assertEqual(reg.unlock("open_workspace", {}, "runner")[0], None)      # runner has no access
        bad = ToolRegistry(tools_cfg(settings={"open_workspace": {"folder": "/"}}))
        group, err = bad.unlock("open_workspace", {}, "basic")
        self.assertIsNone(group); self.assertTrue(err.startswith("Error:"))


class RestartFlowTests(Sandbox):
    def make(self, replies, **cfg):
        c = FakeClient(replies)
        cfg.setdefault("settings", {"open_workspace": {"folder": str(self.root)}})
        config = tools_cfg(**cfg)
        reg = ToolRegistry(config)
        reg.tools = {t.name: t for t in [FakeTool(), *ws.TOOLS]}
        return Orchestrator(config, client=c, tools=reg), c

    @staticmethod
    def offered(c, i):
        return {s["function"]["name"] for s in (c.calls[i][2] or [])}

    def test_full_flow_restarts_clean_with_file_tools(self):
        o, c = self.make([DELEGATE, call("open_workspace", "{}"), call("write_file", '{"path":"hi.txt","content":"hello"}', "w1"),
                          "Saved it."])
        msgs = []
        r = o.ask("save hello to hi.txt", status_callback=msgs.append)
        self.assertEqual((r.text, r.model), ("Saved it.", "basic"))
        self.assertEqual((self.root / "hi.txt").read_text(), "hello")
        # calls: 0 router, 1 basic (locked), 2 basic restarted, 3 basic after write
        self.assertIn("open_workspace", self.offered(c, 1)); self.assertNotIn("write_file", self.offered(c, 1))
        self.assertIn("write_file", self.offered(c, 2)); self.assertNotIn("open_workspace", self.offered(c, 2))
        fresh = c.calls[2][1]
        self.assertEqual([m["role"] for m in fresh], ["system", "user"])          # no leftover chain
        self.assertEqual(fresh[1]["content"], "save hello to hi.txt")
        self.assertIn("Workspace is open", fresh[0]["content"])
        self.assertIn("open_workspace", c.calls[1][1][0]["content"])               # gateway hinted in pass 1
        self.assertNotIn("Workspace is open", c.calls[1][1][0]["content"])
        self.assertIn("Opening workspace…", msgs)
        self.assertEqual(c.calls[3][1][-1]["role"], "tool")                         # normal loop continues

    def test_round_budget_starts_over_after_opening(self):
        w = lambda i: call("write_file", f'{{"path":"f{i}.txt","content":"x"}}', f"w{i}")
        o, c = self.make([DELEGATE, call("open_workspace", "{}"), w(1), w(2), "done"], max_rounds=2)
        self.assertEqual(o.ask("q").text, "done")                                   # would be exhausted otherwise
        self.assertTrue((self.root / "f1.txt").exists() and (self.root / "f2.txt").exists())

    def test_earlier_tool_results_are_carried_over(self):
        o, c = self.make([DELEGATE, call("echo", '{"text":"facts"}'), call("open_workspace", "{}"),
                          call("write_file", '{"path":"r.txt","content":"x"}'), "ok"])
        o.ask("research then save")
        carried = c.calls[3][1][0]["content"]                                       # restarted request
        self.assertIn("echoed:facts", carried); self.assertIn("do not repeat", carried)
        self.assertEqual(len(c.calls[3][1]), 2)

    def test_carry_over_is_size_capped(self):
        class Big(FakeTool):
            def run(self, a, s): return "y" * 3000
        o, c = self.make([DELEGATE, call("echo"), call("open_workspace", "{}"), "ok"])
        o.tools.tools["echo"] = Big()
        o.ask("q")
        self.assertLess(len(c.calls[3][1][0]["content"]), 6000 + 1500)

    def test_gateway_alongside_another_call_runs_both(self):
        both = {"content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "echo", "arguments": '{"text":"x"}'}},
            {"id": "b", "type": "function", "function": {"name": "open_workspace", "arguments": "{}"}}]}
        o, c = self.make([DELEGATE, both, "fine"])
        self.assertEqual(o.ask("q").text, "fine")
        self.assertIn("echoed:x", c.calls[2][1][0]["content"])

    def test_gateway_failure_is_reported_and_conversation_continues(self):
        o, c = self.make([DELEGATE, call("open_workspace", "{}"), "sorry, cannot"],
                         settings={"open_workspace": {"folder": "/"}})
        self.assertEqual(o.ask("q").text, "sorry, cannot")
        self.assertTrue(c.calls[2][1][-1]["content"].startswith("Error:"))
        self.assertNotIn("write_file", self.offered(c, 2))                          # nothing unlocked

    def test_gateway_called_again_after_unlock_is_harmless(self):
        o, c = self.make([DELEGATE, call("open_workspace", "{}"), call("open_workspace", "{}"), "ok"])
        self.assertEqual(o.ask("q").text, "ok")
        self.assertEqual(c.calls[3][1][-1]["content"], "Already open.")

    def test_locked_file_tool_called_directly_is_refused(self):
        o, c = self.make([DELEGATE, call("write_file", '{"path":"a.txt","content":"x"}'), "ok"])
        o.ask("q")
        self.assertIn("locked", c.calls[2][1][-1]["content"])
        self.assertFalse((self.root / "a.txt").exists())

    def test_truncated_arguments_get_a_helpful_hint(self):
        o, c = self.make([DELEGATE, call("open_workspace", "{}"),
                          call("write_file", '{"path":"a.txt","content":"half a fi'), "ok"])
        o.ask("q")
        result = c.calls[3][1][-1]["content"]
        self.assertTrue(result.startswith("Error:")); self.assertIn("append=true", result)

    def test_runner_is_told_to_delegate_file_requests(self):
        o, c = self.make(['{"action":"answer","response":"x"}'])
        o.ask("hi")
        router = c.calls[0][1][0]["content"]
        self.assertIn("must be delegated", router)
        self.assertIsNone(c.calls[0][2])                                            # runner got no tools
        o, c = self.make(['{"action":"answer","response":"x"}'], access={"open_workspace": {"runner": True}})
        o.ask("hi")
        self.assertNotIn("must be delegated", c.calls[0][1][0]["content"])           # it can handle files itself
        self.assertEqual(self.offered(c, 0) & {"open_workspace"}, {"open_workspace"})

    def test_runner_can_open_workspace_when_enabled(self):
        o, c = self.make([call("open_workspace", "{}"), call("write_file", '{"path":"r.txt","content":"x"}'),
                          '{"action":"answer","response":"saved"}'], access={"open_workspace": {"runner": True}})
        self.assertEqual(o.ask("save r").text, "saved")
        self.assertTrue((self.root / "r.txt").exists())
        self.assertIn("ROUTE", c.calls[1][1][0]["content"])                         # router prompt survives restart


if __name__ == "__main__":
    unittest.main()
