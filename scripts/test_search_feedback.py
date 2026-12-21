"""Check literal search feedback and the outbound evidence on a real graph."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import probe_search_feedback as p
from ai_automate_contro.ai.file_search import grep_project_text_tool


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_search_modes(self):
        (self.root / "a.txt").write_text("a|b\nopen_browser\n", encoding="utf8")
        for args in [dict(pattern="a|b"), dict(pattern="open_browser|navigate", literal=False),
                     dict(pattern="absent"), dict(pattern="x|y", root_path="missing")]:
            raw = json.dumps(grep_project_text_tool(self.root, **args))
            self.assertEqual(p.feedback(raw), raw)
        result = grep_project_text_tool(self.root, pattern="x|y")
        self.assertEqual(json.loads(p.feedback(json.dumps(result))), dict(result, hint=p.HINT))

    def test_graph(self):
        b = p.blind
        original = b.Trial, b.BlindTransport
        model = b.loop.ae.OfflineModel()
        args = dict(root_path="handbook", pattern="open_browser|navigate", max_matches=2)
        plan = dict(items=[dict(title="查询", status="in_progress")],
                    goal=dict(objective="查询", acceptance=["核对结果"]))
        replies = iter([(p.SEARCH, args), (p.SEARCH, dict(args, literal=False)),
                        ("update_work_plan", plan), (p.SEARCH, dict(args, literal=False)),
                        ("read_project_file_slice", dict(path="handbook/README.md", line_count=1)), "done"])
        model.reply = lambda body: next(replies)
        p.run(self.root, b.CASES[0], "fake-key", sender=lambda c, r, **kw: model.send(r, **kw))
        self.assertEqual(original, (b.Trial, b.BlindTransport))
        self.assertEqual(len(list(self.root.glob("search-out-*.json"))), 2)
        # Reply 2 is blocked by the real work plan guard, with no dispatch.
        self.assertIn("未执行", model.requests[2]["messages"][-1]["content"])
        for n, dispatched in [(1, 1), (4, 3)]:
            out = b.loop.read(self.root / f"search-out-{n+1:02}.json")
            self.assertEqual((out["first"], out["last"]), (dispatched, dispatched))
            self.assertEqual(out["messages"], model.requests[n]["messages"][-2:])
            assistant, tool = out["messages"]
            call, = assistant["tool_calls"]
            self.assertEqual(call["id"], tool["tool_call_id"])
            native = b.loop.read(self.root / f"reply-{n:02}.json")
            self.assertEqual(call["id"], native["id"])
            result = b.loop.read(self.root / f"tool-{dispatched:02}.json")["result"]
            self.assertEqual(json.loads(tool["content"]), result)
            self.assertEqual(result.get("hint"), p.HINT if n == 1 else None)
            self.assertEqual(result["match_count"], 0 if n == 1 else 2)

    def test_failure_restores_original(self):
        b = p.blind
        original = b.Trial, b.BlindTransport
        (self.root / "plans").mkdir()
        with self.assertRaises(FileExistsError):
            p.run(self.root, b.CASES[0], "fake-key", sender=self.fail)
        self.assertEqual(original, (b.Trial, b.BlindTransport))

    def test_package_through_candidate(self):
        import test_blind_terminal as original

        case = original.BlindTests("test_offline_browser_and_independent_verdict")
        case.setUp()
        self.addCleanup(case.doCleanups)
        with patch.object(p.blind, "Trial", p.SearchTrial), patch.object(
                p.blind, "BlindTransport", p.SearchTransport):
            case.test_offline_browser_and_independent_verdict()
        records = [p.blind.loop.read(f) for f in case.root.glob("tool-*.json")]
        created, = [t for t in records if t["name"] == "create_plan_package"]
        self.assertTrue(created["result"]["ok"])
        self.assertEqual(created["args"]["name"], "report")


if __name__ == "__main__":
    unittest.main()
