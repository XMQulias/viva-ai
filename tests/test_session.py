"""Prompt commands (/ws, /mem, ...) and session memory."""
import json, shutil, tempfile, unittest
from pathlib import Path

from app.commands import Command, CommandError, CommandRegistry
from app.memory import CUT_MARK, SessionMemory
from app.orchestrator import Orchestrator
from app.attachments import ImageAttachment
from app.tools import ToolRegistry
from app.tools import workspace as ws
from tests.test_core import CONFIG, FakeClient, make_png
from tests.test_tools import FakeTool, call, tools_cfg

ANSWER = lambda text: json.dumps({"action": "answer", "response": text})
DELEGATE = '{"action":"delegate","target":"basic"}'


class ParsingTests(unittest.TestCase):
    def parse(self, text, **commands):
        return CommandRegistry({"commands": commands}).parse(text)

    def test_commands_stack_in_any_order_and_case(self):
        for text in ("/ws /mem do it", "/mem /ws do it", "/WS /Mem\ndo it", "  /ws   /mem   do it"):
            prompt, o = self.parse(text)
            self.assertEqual((prompt, o.role, o.unlock, o.memory), ("do it", "basic", ["workspace"], True), text)

    def test_parsing_stops_at_first_non_command(self):
        for text, expected in (("/etc/hosts explain", "/etc/hosts explain"), ("/wsx hi", "/wsx hi"),
                               ("/ws /nope hi", "/nope hi"), ("hi /ws", "hi /ws"), ("plain", "plain")):
            self.assertEqual(self.parse(text)[0], expected, text)
        self.assertEqual(self.parse("hello /mem there")[1].memory, None)      # not at the start: ignored

    def test_command_only_prompt_leaves_empty_request(self):
        prompt, o = self.parse("/mem")
        self.assertEqual((prompt, o.memory, o.require_prompt), ("", True, ""))
        self.assertEqual(self.parse("/ws")[1].require_prompt, "/ws")

    def test_later_commands_override_earlier(self):
        self.assertFalse(self.parse("/mem /nomem x")[1].memory)
        self.assertTrue(self.parse("/nomem /mem x")[1].memory)
        self.assertTrue(self.parse("/forget x")[1].forget)

    def test_triggers_are_configurable_with_aliases(self):
        prompt, o = self.parse("/work hi", ws={"triggers": "/ws, /Work", "model": "deep"})
        self.assertEqual((prompt, o.role), ("hi", "deep"))
        self.assertEqual(self.parse("/ws hi", ws={"triggers": "/work"})[0], "/ws hi")   # old one is gone

    def test_unknown_ws_model_falls_back_to_basic(self):
        self.assertEqual(self.parse("/ws x", ws={"model": "runner"})[1].role, "basic")

    def test_settings_validation(self):
        reg = CommandRegistry({})
        reg.validate({})                                                                # defaults are valid
        bad = [{"ws": {"triggers": "ws"}}, {"ws": {"triggers": "/a b"}}, {"ws": {"triggers": ""}},
               {"ws": {"triggers": "/"}}, {"ws": {"triggers": "/mem"}}, {"ws": {"model": "runner"}},
               {"mem": {"triggers": "/forget"}}]
        for values in bad:
            with self.assertRaises(ValueError, msg=str(values)): reg.validate(values)

    def test_new_commands_plug_in(self):
        class Shout(Command):
            name, defaults = "shout", {"triggers": "/shout"}
            def apply(self, opts, settings, token): opts.tags.append("loud")
        reg = CommandRegistry({}, commands=[Shout()])
        prompt, o = reg.parse("/shout hi")
        self.assertEqual((prompt, o.tags), ("hi", ["loud"]))
        self.assertEqual(reg.trigger_for("shout"), "/shout")


class MemoryTests(unittest.TestCase):
    def mem(self, **limits):
        return SessionMemory({"memory": limits})

    def test_default_state_comes_from_config(self):
        self.assertFalse(self.mem().enabled)
        self.assertTrue(self.mem(default_on=True).enabled)
        self.assertFalse(SessionMemory({}).enabled)                                      # no memory section at all

    def test_messages_in_order_and_formatters(self):
        m = self.mem(); m.add("q1", "a1"); m.add("q2", "a2")
        self.assertEqual([x["content"] for x in m.messages()], ["q1", "a1", "q2", "a2"])
        self.assertEqual([x["role"] for x in m.messages()], ["user", "assistant"] * 2)
        out = m.messages(lambda t: "U:" + t, lambda t: "A:" + t)
        self.assertEqual(out[0]["content"], "U:q1"); self.assertEqual(out[1]["content"], "A:a1")

    def test_max_turns_drops_oldest(self):
        m = self.mem(max_turns=2)
        for i in range(5): m.add(f"q{i}", f"a{i}")
        self.assertEqual([t[0] for t in m.turns], ["q3", "q4"])

    def test_max_chars_drops_oldest_but_keeps_last(self):
        m = self.mem(max_chars=1000)
        for i in range(6): m.add(f"q{i}", "x" * 150)
        total = sum(len(u) + len(a) for u, a in m.turns)
        self.assertLessEqual(total, 1000); self.assertEqual(m.turns[-1][0], "q5")
        self.assertGreater(len(m.turns), 1)

    def test_one_huge_answer_is_cut_to_half_the_budget_and_stays(self):
        m = self.mem(max_chars=1000); m.add("old", "short"); m.add("q", "y" * 50_000)
        self.assertTrue(m.turns[-1][1].endswith(CUT_MARK))
        self.assertLessEqual(len(m.turns[-1][1]), 500)                                   # never more than half the budget
        self.assertEqual(m.turns[-1][0], "q")                                            # the newest exchange is always kept
        self.assertLessEqual(sum(len(u) + len(a) for u, a in m.turns), 1000)

    def test_lowering_limits_applies_to_existing_history(self):
        cfg = {"memory": {"max_turns": 10}}; m = SessionMemory(cfg)
        for i in range(6): m.add(f"q{i}", "a")
        cfg["memory"]["max_turns"] = 2
        self.assertEqual(len(m.messages()), 4)

    def test_clear_and_status_text(self):
        m = self.mem(); self.assertEqual(m.status_text(), "")
        m.enabled = True; self.assertEqual(m.status_text(), "Memory on · 0 exchanges")
        m.add("q", "a"); self.assertEqual(m.status_text(), "Memory on · 1 exchange")
        m.clear(); self.assertEqual(len(m), 0)


class SessionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "workspace"

    def make(self, replies, config_extra=None, tools=None, **cfg):
        c = FakeClient(replies)
        cfg.setdefault("settings", {"open_workspace": {"folder": str(self.root)}})
        config = dict(tools_cfg(**cfg), **(config_extra or {}))
        reg = ToolRegistry(config)
        reg.tools = {t.name: t for t in (tools or [FakeTool(), *ws.TOOLS])}
        return Orchestrator(config, client=c, tools=reg), c

    @staticmethod
    def roles(c, i): return [m["role"] for m in c.calls[i][1]]
    @staticmethod
    def offered(c, i): return {s["function"]["name"] for s in (c.calls[i][2] or [])}


class WorkspaceCommandTests(SessionBase):
    def test_ws_skips_runner_and_opens_workspace_for_basic(self):
        o, c = self.make([call("write_file", '{"path":"n.txt","content":"hi"}'), "Saved."])
        msgs = []
        r = o.ask("/ws save hi to n.txt", status_callback=msgs.append)
        self.assertEqual((r.text, r.model, r.tags), ("Saved.", "basic", ("workspace",)))
        self.assertEqual(c.calls[0][0], "inst-b")                                        # first call went to Basic: no router
        self.assertEqual(len(c.calls), 2)
        self.assertEqual(c.calls[0][1][1]["content"], "save hi to n.txt")                # command not shown to the model
        self.assertIn("Workspace is open", c.calls[0][1][0]["content"])
        self.assertIn("write_file", self.offered(c, 0)); self.assertNotIn("open_workspace", self.offered(c, 0))
        self.assertEqual((self.root / "n.txt").read_text(), "hi")
        self.assertIn("Workspace · sending to Basic…", msgs)
        self.assertEqual(c.events[-2:], [("unload", "inst-b"), ("load", "r")])           # runner restored as usual

    def test_ws_model_is_configurable(self):
        o, c = self.make(["ok"], config_extra={"commands": {"ws": {"model": "deep"}}})
        self.assertEqual(o.ask("/ws hi").model, "deep"); self.assertEqual(c.calls[0][0], "inst-d")

    def test_ws_with_image_goes_to_deep_still_with_workspace(self):
        o, c = self.make(["ok"])
        r = o.ask("/ws describe", [ImageAttachment(make_png(1, 1))])
        self.assertEqual(r.model, "deep"); self.assertIn("write_file", self.offered(c, 0))

    def test_ws_alone_asks_for_a_request_and_changes_nothing(self):
        o, c = self.make([])
        with self.assertRaises(CommandError) as ctx: o.ask("/mem /ws")
        self.assertIn("/ws", str(ctx.exception))
        self.assertFalse(o.memory.enabled); self.assertEqual((c.calls, c.events), ([], []))

    def test_ws_refused_when_basic_has_no_access_and_nothing_is_touched(self):
        o, c = self.make([], access={"open_workspace": {"basic": False}})
        with self.assertRaises(CommandError) as ctx: o.ask("/mem /ws hi")
        self.assertIn("open_workspace", str(ctx.exception)); self.assertIn("Basic", str(ctx.exception))
        self.assertFalse(o.memory.enabled); self.assertEqual((c.calls, c.events), ([], []))

    def test_ws_reports_unusable_workspace_folder(self):
        o, c = self.make([], settings={"open_workspace": {"folder": "/"}})
        with self.assertRaises(CommandError) as ctx: o.ask("/ws hi")
        self.assertIn("workspace folder", str(ctx.exception)); self.assertEqual(c.events, [])

    def test_ws_without_the_workspace_tools_installed_is_a_clear_error(self):
        o, c = self.make([], tools=[FakeTool()])
        with self.assertRaises(CommandError): o.ask("/ws hi")

    def test_ws_task_can_still_use_other_tools_and_restart_logic(self):
        o, c = self.make([call("echo"), "done"])
        o.tools.tools["echo"].default_access = ("basic",)
        self.assertEqual(o.ask("/ws hi").text, "done")
        self.assertIn("echo", self.offered(c, 0))


class MemoryFlowTests(SessionBase):
    def test_mem_alone_is_a_status_notice_with_no_model_call(self):
        o, c = self.make([])
        r = o.ask("/mem")
        self.assertTrue(r.notice); self.assertIn("on", r.text); self.assertTrue(o.memory.enabled)
        self.assertEqual((c.calls, c.events), ([], []))

    def test_notice_texts(self):
        o, c = self.make([])
        self.assertEqual(o.ask("/mem").text, "Session memory on")
        self.assertEqual(o.ask("/forget").text, "Memory cleared")
        self.assertEqual(o.ask("/nomem").text, "Session memory off (history cleared)")
        self.assertEqual(o.ask("/forget /mem").text, "Session memory on (history cleared)")

    def test_memory_is_off_by_default_and_nothing_is_recorded(self):
        o, c = self.make([ANSWER("a1"), ANSWER("a2")])
        o.ask("q1"); o.ask("q2")
        self.assertEqual(len(o.memory), 0); self.assertEqual(self.roles(c, 1), ["system", "user"])

    def test_runner_conversation_is_remembered_in_the_routers_format(self):
        o, c = self.make([ANSWER("Paris"), ANSWER("About 2 million")])
        o.ask("/mem Capital of France?")
        r = o.ask("And its population?")                                                 # no command needed: memory is sticky
        self.assertEqual((r.text, r.tags), ("About 2 million", ("memory",)))
        self.assertEqual(self.roles(c, 1), ["system", "user", "assistant", "user"])
        msgs = c.calls[1][1]
        self.assertEqual(msgs[1]["content"], "User request:\nCapital of France?")
        self.assertEqual(json.loads(msgs[2]["content"]), {"action": "answer", "response": "Paris"})
        self.assertIn("And its population?", msgs[3]["content"])
        self.assertEqual(o.memory.turns, [("Capital of France?", "Paris"), ("And its population?", "About 2 million")])

    def test_delegated_models_get_plain_history(self):
        o, c = self.make([ANSWER("Paris"), DELEGATE, "Because of history."])
        o.ask("/mem Capital of France?")
        r = o.ask("Why is it the capital?")
        self.assertEqual(r.model, "basic")
        msgs = c.calls[2][1]                                                             # call 0 router, 1 router, 2 basic
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "user"])
        self.assertEqual((msgs[1]["content"], msgs[2]["content"], msgs[3]["content"]),
                         ("Capital of France?", "Paris", "Why is it the capital?"))

    def test_routing_disabled_uses_plain_history_with_runner(self):
        o, c = self.make(["a1", "a2"], config_extra={"routing": {**CONFIG["routing"], "enabled": False}})
        o.ask("/mem q1"); o.ask("q2")
        self.assertEqual([m["content"] for m in c.calls[1][1][1:]], ["q1", "a1", "q2"])

    def test_ws_and_mem_stack_and_history_reaches_the_workspace_request(self):
        o, c = self.make(["first answer", "second answer"])
        r1 = o.ask("/ws /mem first question")                                            # one prompt, two commands
        self.assertEqual((r1.model, r1.tags), ("basic", ("workspace", "memory")))
        self.assertEqual(o.memory.turns, [("first question", "first answer")])
        r2 = o.ask("/ws second question")                                                # memory is still on: no /mem needed
        self.assertEqual(r2.tags, ("workspace", "memory"))
        self.assertEqual(self.roles(c, 1), ["system", "user", "assistant", "user"])
        self.assertEqual((c.calls[1][1][1]["content"], c.calls[1][1][2]["content"]), ("first question", "first answer"))
        self.assertIn("Workspace is open", c.calls[1][1][0]["content"])                  # and the workspace was pre-opened

    def test_gateway_restart_by_model_keeps_history(self):
        o, c = self.make([ANSWER("x"), DELEGATE, call("open_workspace", "{}"), "ok"])
        o.ask("/mem hello")
        o.ask("save it")                                                                 # calls 1 router, 2 basic, 3 restarted basic
        self.assertEqual(self.roles(c, 2), ["system", "user", "assistant", "user"])
        self.assertEqual(self.roles(c, 3), ["system", "user", "assistant", "user"])      # restart: history kept, no chain of thought
        self.assertIn("Workspace is open", c.calls[3][1][0]["content"])

    def test_nomem_wipes_and_disables_and_this_turn_is_clean(self):
        o, c = self.make([ANSWER("a1"), ANSWER("a2"), ANSWER("a3")])
        o.ask("/mem q1")
        o.ask("/nomem q2")
        self.assertEqual(self.roles(c, 1), ["system", "user"]); self.assertEqual((o.memory.enabled, len(o.memory)), (False, 0))
        o.ask("/mem q3")
        self.assertEqual(self.roles(c, 2), ["system", "user"])                           # q1 was really forgotten

    def test_forget_clears_but_keeps_memory_on(self):
        o, c = self.make([ANSWER("a1"), ANSWER("a2")])
        o.ask("/mem q1"); o.ask("/forget q2")
        self.assertEqual(self.roles(c, 1), ["system", "user"])
        self.assertEqual(o.memory.turns, [("q2", "a2")])                                 # still on: q2 recorded

    def test_failed_request_is_not_remembered(self):
        o, c = self.make([])
        c.chat_message = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        with self.assertRaises(RuntimeError): o.ask("/mem q")
        self.assertEqual(len(o.memory), 0); self.assertTrue(o.memory.enabled)

    def test_images_are_remembered_as_a_marker_only(self):
        o, c = self.make(["a cat", "yes"])
        o.ask("/mem what is this?", [ImageAttachment(make_png(1, 1))])
        o.ask("/mem and now?", [ImageAttachment(make_png(1, 1)), ImageAttachment(make_png(1, 1))])
        self.assertEqual(o.memory.turns[0][0], "what is this? [1 image attached]")
        self.assertEqual(o.memory.turns[1][0], "and now? [2 images attached]")
        self.assertEqual(json.dumps(c.calls[1][1][1]).count("base64"), 0)                # no image data in history

    def test_default_on_setting(self):
        o, c = self.make([ANSWER("a1"), ANSWER("a2")], config_extra={"memory": {"default_on": True}})
        o.ask("q1"); o.ask("q2")
        self.assertEqual(self.roles(c, 1), ["system", "user", "assistant", "user"])
        o.ask("/nomem")
        self.assertFalse(o.memory.enabled)

    def test_runner_json_contract_text_not_polluted_by_commands(self):
        o, c = self.make([ANSWER("ok")])
        o.ask("/mem hello there")
        self.assertIn("hello there", c.calls[0][1][-1]["content"]); self.assertNotIn("/mem", c.calls[0][1][-1]["content"])


if __name__ == "__main__":
    unittest.main()
