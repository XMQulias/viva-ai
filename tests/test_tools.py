import unittest
from unittest import mock

from app.orchestrator import Orchestrator
from app.tools import ToolRegistry, _http
from app.tools.base import Tool, ToolError
from app.tools.fetch_page import FetchPage
from app.tools.web_search import WebSearch, parse_results
from tests.test_core import CONFIG, FakeClient

HTML_PAGE = """<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&rut=x">Example <b>A</b></a>
<a class="result__snippet" href="x">First   snippet with <b>bold</b> words.</a>
<div class="result result--ad"><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Ad</a>
<a class="result__snippet">buy now</a></div>
<a class="result__a" href="https://example.org/b">Plain link</a>
<a class="result__snippet">Second snippet.</a>"""

LITE_PAGE = """<table><tr><td><a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Flite.example%2F1" class='result-link'>Lite one</a></td></tr>
<tr><td class='result-snippet'>Lite <b>snippet</b></td></tr></table>"""

ARTICLE = """<html><head><title>My  Page</title><style>.x{}</style></head><body>
<nav><a>Home</a> <a>About us and more links here ok</a></nav>
<main><h1>Big Heading</h1>
<p>""" + ("This is a long sentence about the topic at hand. " * 20) + """</p>
<p>Short bit</p><script>var secret = "no";</script>
<p>Second real paragraph with enough words to survive the filter.</p></main>
<footer>Copyright footer text that should never appear anywhere</footer></body></html>"""


def tools_cfg(**overrides):
    return dict(CONFIG, tools={"max_rounds": 2, "access": {}, "settings": {}, **overrides})


class FakeTool(Tool):
    name, description = "echo", "echo back"
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}}
    default_access = ("basic",)
    def run(self, args, settings): return "echoed:" + args.get("text", "")


def call(name, args='{"text":"hi"}', id="c1"):
    return {"content": "", "tool_calls": [{"id": id, "type": "function", "function": {"name": name, "arguments": args}}]}


class ParsingTests(unittest.TestCase):
    def test_html_layout_unwraps_links_and_drops_ads(self):
        r = parse_results(HTML_PAGE)
        self.assertEqual([x["url"] for x in r], ["https://example.com/a", "https://example.org/b"])
        self.assertEqual(r[0]["title"], "Example A")
        self.assertEqual(r[0]["snippet"], "First snippet with bold words.")

    def test_lite_layout(self):
        r = parse_results(LITE_PAGE)
        self.assertEqual(r, [{"title": "Lite one", "url": "https://lite.example/1", "snippet": "Lite snippet"}])

    def test_search_formats_trims_and_falls_back(self):
        ws, pages = WebSearch(), iter(["<html>nothing</html>", LITE_PAGE])
        with mock.patch.object(_http, "fetch", side_effect=lambda *a, **k: mock.Mock(text=lambda: next(pages))):
            out = ws.run({"query": "x"}, dict(ws.defaults))
        self.assertIn("1. Lite one\n   https://lite.example/1", out)

    def test_search_reports_block_and_empty(self):
        ws = WebSearch()
        for page, expect in (("<div class='anomaly-modal'>", ToolError), ("<html></html>", None)):
            with mock.patch.object(_http, "fetch", return_value=mock.Mock(text=lambda p=page: p)):
                if expect:
                    with self.assertRaises(ToolError): ws.run({"query": "x"}, dict(ws.defaults))
                else:
                    self.assertEqual(ws.run({"query": "x"}, dict(ws.defaults)), "No results found.")

    def test_fetch_page_extracts_trims_and_continues(self):
        fp, fake = FetchPage(), mock.Mock(content_type="text/html", url="https://e.com/p", text=lambda: ARTICLE)
        with mock.patch.object(_http, "fetch", return_value=fake):
            out = fp.run({"url": "https://e.com/p"}, {"max_chars": 300, "timeout_seconds": 5})
            self.assertTrue(out.startswith("My Page\nhttps://e.com/p\n[characters 0-"))
            self.assertIn("start=", out)
            self.assertLess(len(out), 520)
            for junk in ("Home", "secret", "Copyright", "Short bit"):
                self.assertNotIn(junk, out)
            full = fp.run({"url": "u"}, {"max_chars": 5000, "timeout_seconds": 5})
            self.assertIn("## Big Heading", full); self.assertIn("Second real paragraph", full)
            more = fp.run({"url": "u", "start": 300}, {"max_chars": 5000, "timeout_seconds": 5})
            self.assertIn("characters 300-", more)

    def test_private_addresses_blocked(self):
        for url in ("http://localhost:1234/api/v1/models", "http://127.0.0.1/", "http://192.168.1.1/",
                    "http://10.0.0.5/", "http://169.254.169.254/", "file:///etc/passwd", "ftp://x.com/"):
            with self.assertRaises(ToolError, msg=url): _http.check_public_url(url)


class RegistryAndLoopTests(unittest.TestCase):
    def test_discovery_and_default_access(self):
        reg = ToolRegistry(tools_cfg())
        self.assertEqual(set(reg.tools), {"web_search", "fetch_page", "open_workspace", "list_files",
                                          "read_file", "write_file", "delete_file"})
        self.assertFalse(reg.allowed("runner", "web_search"))      # opt-in for Runner
        self.assertTrue(reg.allowed("basic", "web_search") and reg.allowed("deep", "fetch_page"))

    def test_config_controls_access_per_role(self):
        reg = ToolRegistry(tools_cfg(access={"web_search": {"runner": True, "deep": False}}))
        self.assertTrue(reg.allowed("runner", "web_search"))
        self.assertFalse(reg.allowed("deep", "web_search"))
        self.assertTrue(reg.allowed("basic", "web_search"))        # unset -> tool default

    def make(self, replies, **cfg):
        c = FakeClient(replies); config = tools_cfg(**cfg)
        reg = ToolRegistry(config); reg.tools = {"echo": FakeTool()}
        return Orchestrator(config, client=c, tools=reg), c

    def test_tool_loop_runs_tool_and_returns_final_answer(self):
        o, c = self.make(['{"action":"delegate","target":"basic"}', call("echo"), "final"])
        msgs = []
        r = o.ask("q", status_callback=msgs.append)
        self.assertEqual((r.text, r.model), ("final", "basic"))
        tool_msg = c.calls[2][1][-1]
        self.assertEqual((tool_msg["role"], tool_msg["content"], tool_msg["tool_call_id"]), ("tool", "echoed:hi", "c1"))
        self.assertIn("echo", c.calls[1][1][0]["content"])         # system prompt mentions the tool
        self.assertIsNotNone(c.calls[1][2])                        # tools were offered to Basic
        self.assertIn("Using echo…", msgs)

    def test_runner_gets_no_tools_unless_enabled_then_can_use_them(self):
        o, c = self.make(['{"action":"answer","response":"x"}'])
        o.ask("q"); self.assertIsNone(c.calls[0][2])
        o, c = self.make([call("echo"), '{"action":"answer","response":"from runner"}'],
                         access={"echo": {"runner": True}})
        self.assertEqual(o.ask("q").text, "from runner"); self.assertIsNotNone(c.calls[0][2])

    def test_unavailable_tool_call_is_refused(self):
        o, c = self.make(['{"action":"delegate","target":"deep"}', call("web_search", '{"query":"x"}'), "done"])
        self.assertEqual(o.ask("q").text, "done")
        self.assertIn("not available", c.calls[2][1][-1]["content"])

    def test_round_limit_forces_final_answer_without_tools(self):
        o, c = self.make(['{"action":"delegate","target":"basic"}', call("echo"), call("echo"), "forced"])
        self.assertEqual(o.ask("q").text, "forced")                 # max_rounds = 2
        self.assertIsNone(c.calls[-1][2])

    def test_bad_arguments_and_tool_crash_do_not_break_loop(self):
        class Boom(FakeTool):
            def run(self, a, s): raise ValueError("kaput")
        o, c = self.make(['{"action":"delegate","target":"basic"}', call("echo", "{not json"), "ok"])
        o.tools.tools = {"echo": Boom()}
        self.assertEqual(o.ask("q").text, "ok")
        self.assertIn("kaput", c.calls[2][1][-1]["content"])

    def test_oversized_result_truncated(self):
        class Big(FakeTool):
            def run(self, a, s): return "x" * 9000
        reg = ToolRegistry(tools_cfg(max_result_chars=100)); reg.tools = {"echo": Big()}
        self.assertTrue(reg.run("echo", {}, "basic").endswith("[result truncated]"))

if __name__ == "__main__":
    unittest.main()


class PromptInjectionTests(unittest.TestCase):
    """Regression: every configured prompt must actually reach the model."""
    def run_case(self, replies, **prompt_overrides):
        cfg = dict(tools_cfg(), prompts={**CONFIG["prompts"], **prompt_overrides})
        c = FakeClient(replies); reg = ToolRegistry(cfg); reg.tools = {}
        return Orchestrator(cfg, client=c, tools=reg), c

    def system(self, c, i):
        return c.calls[i][1][0]["content"]

    def test_router_call_includes_runner_persona(self):
        o, c = self.run_case(['{"action":"answer","response":"x"}'], runner_system="PERSONA-X", router="ROUTING-RULES")
        o.ask("hi")
        self.assertIn("PERSONA-X", self.system(c, 0))
        self.assertIn("ROUTING-RULES", self.system(c, 0))
        self.assertLess(self.system(c, 0).index("PERSONA-X"), self.system(c, 0).index("ROUTING-RULES"))

    def test_shared_prompt_reaches_every_model(self):
        o, c = self.run_case(['{"action":"delegate","target":"deep"}', "ok"], shared_system="SHARED-RULE", deep_system="DEEP-ONLY")
        o.ask("hard")
        for i in (0, 1):  # runner router call, then deep
            self.assertIn("SHARED-RULE", self.system(c, i))
        self.assertIn("DEEP-ONLY", self.system(c, 1))
        self.assertNotIn("DEEP-ONLY", self.system(c, 0))
