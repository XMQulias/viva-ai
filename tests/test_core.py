import base64, struct, unittest, zlib
from app.attachments import ImageAttachment, sniff_mime
from app.lmstudio import LMStudioError
from app.orchestrator import Orchestrator, strip_thinking

def make_png(w, h):
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))

CONFIG = {
    "models": {"runner": "r", "basic": "b", "deep": "d"},
    "model_options": {"context_length": 4096, "temperature": 0.5, "max_tokens": 100, "flash_attention": True},
    "routing": {"enabled": True, "unload_runner_during_delegation": True, "restore_runner_after_request": True},
    "prompts": {"runner_system": "R", "router": "ROUTE", "basic_system": "B", "deep_system": "D"},
}

class FakeClient:
    def __init__(self, replies):
        self.replies, self.calls, self.events = list(replies), [], []
    def load_model(self, model, ctx, fa):
        self.events.append(("load", model)); return "inst-" + model
    def unload_model(self, inst):
        self.events.append(("unload", inst))
    def chat_message(self, inst, messages, temp, max_tokens, tools=None):
        self.calls.append((inst, list(messages), tools))
        r = self.replies.pop(0)
        return r if isinstance(r, dict) else {"content": r}

class Tests(unittest.TestCase):
    def orch(self, replies):
        c = FakeClient(replies); return Orchestrator(CONFIG, client=c), c

    def test_image_goes_to_deep_and_skips_router(self):
        o, c = self.orch(["a cat"])
        reply = o.ask("what is this?", [ImageAttachment(make_png(2, 2))])
        self.assertEqual((reply.text, reply.model), ("a cat", "deep"))
        self.assertEqual(len(c.calls), 1)                      # router never ran
        self.assertEqual(c.calls[0][0], "inst-d")
        content = c.calls[0][1][1]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "what is this?"})
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(c.events[-2:], [("unload", "inst-d"), ("load", "r")])  # runner restored

    def test_image_even_when_routing_disabled(self):
        cfg = dict(CONFIG, routing=dict(CONFIG["routing"], enabled=False))
        c = FakeClient(["ok"]); o = Orchestrator(cfg, client=c)
        self.assertEqual(o.ask("x", [ImageAttachment(make_png(1, 1))]).model, "deep")

    def test_image_only_gets_default_prompt(self):
        o, c = self.orch(["ok"]); o.ask("", [ImageAttachment(make_png(1, 1))])
        self.assertEqual(c.calls[0][1][1]["content"][0]["text"], "Describe the attached image.")

    def test_text_answer_by_runner(self):
        o, _ = self.orch(['{"action":"answer","response":"hi"}'])
        self.assertEqual(o.ask("hello").text, "hi")

    def test_json_wrapped_in_chatter_still_parsed(self):   # the old regex bug
        o, _ = self.orch(['Sure! {"action":"answer","response":"hi"} done'])
        self.assertEqual(o.ask("hello").text, "hi")

    def test_delegate_text_and_thinking_stripped(self):
        o, c = self.orch(['<think>hmm</think>{"action":"delegate","target":"deep","thinking":"x"}', "<think>a</think>result"])
        msgs = []
        r = o.ask("hard", status_callback=msgs.append)
        self.assertEqual((r.text, r.model, msgs), ("result", "deep", ["x"]))
        self.assertIsInstance(c.calls[1][1][1]["content"], str)  # text-only stays a plain string

    def test_runner_restore_failure_does_not_lose_answer(self):
        o, c = self.orch(['{"action":"delegate","target":"basic"}', "answer"])
        orig = c.load_model
        def flaky(m, *a):
            if m == "r" and ("unload", "inst-b") in c.events: raise LMStudioError("boom")
            return orig(m, *a)
        c.load_model = flaky
        self.assertEqual(o.ask("q").text, "answer")

    def test_vision_error_gets_hint(self):
        o, c = self.orch([])
        c.chat_message = lambda *a, **k: (_ for _ in ()).throw(LMStudioError("HTTP 400"))
        with self.assertRaises(LMStudioError) as ctx:
            o.ask("x", [ImageAttachment(make_png(1, 1))])
        self.assertIn("vision-capable", str(ctx.exception))

    def test_strip_thinking_variants(self):
        self.assertEqual(strip_thinking("reasoning</think>answer"), "answer")
        self.assertEqual(strip_thinking("<think>only thinking, cut off"), "<think>only thinking, cut off")

    def test_attachment_parsing(self):
        png = make_png(37, 11); a = ImageAttachment(png)
        self.assertEqual((sniff_mime(png), a.dimensions()), ("image/png", (37, 11)))
        self.assertIsNone(sniff_mime(b"not an image"))
        self.assertEqual(base64.b64decode(a.data_url().split(",", 1)[1]), png)

if __name__ == "__main__":
    unittest.main()
