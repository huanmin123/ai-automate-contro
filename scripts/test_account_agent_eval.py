"""Offline checks for the terminal agent and its evidence boundary."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from playwright.sync_api import sync_playwright

import account_agent_eval as ae


class AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "run"

    def read(self, name):
        return json.loads((self.folder / name).read_text(encoding="utf8"))

    def test_only_task_and_visible_page_reach_model(self):
        model = ae.OfflineModel()
        trial = ae.run_trial(self.browser, "baseline", self.folder, model)
        self.assertTrue(trial["ok"], trial)
        self.assertEqual(set(trial), {"ok", "score", "verdict", "elapsed_ms"})
        self.assertEqual(len(model.requests), 3)
        task = self.read("task.json")
        self.assertEqual(set(task), {"url", "inputs", "request"})
        for index, body in enumerate(model.requests):
            self.assertCountEqual([t["function"]["name"] for t in body["tools"]], ["read_page", "submit_login"])
            messages = body["messages"]
            self.assertEqual([m["role"] for m in messages], ["system", "user"] + ["assistant", "tool"] * index)
            self.assertEqual(json.loads(messages[1]["content"]), task)
            raw = json.dumps(body, ensure_ascii=False)
            for hidden in ("baseline", "seed", "server.mjs", "plan.json", "score.json", "expected_delta",
                           self.folder.parent.name, ae.ev.ROOT.name):
                self.assertNotIn(hidden, raw)
            if index < 2:
                for row in self.read("seed.json"):
                    self.assertNotIn(row["id"], raw)
            for message in messages[3::2]:
                self.assertEqual(set(json.loads(message["content"])),
                                 {"labels", "buttons", "table", "headers", "total_text"})

    def test_no_login_even_with_correct_rows(self):
        class Guess(ae.OfflineModel):
            def reply(self, body):
                rows = [dict(id=key, amount=value) for key, value in ae.ev.BASE]
                return json.dumps(dict(rows=rows, verdict="passed", delta=0))

        trial = ae.run_trial(self.browser, "baseline", self.folder, Guess())
        self.assertEqual(self.read("posts.json"), [])
        self.assertEqual(trial["score"]["error"], "登录证据不符")
        self.assertFalse(trial["ok"])

    def test_repeat_rejected_before_second_post(self):
        class Repeat(ae.OfflineModel):
            def reply(self, body):
                if len(self.requests) == 3:
                    return "submit_login", ae.ev.INPUTS.copy()
                return super().reply(body)

        trial = ae.run_trial(self.browser, "baseline", self.folder, Repeat())
        self.assertEqual(self.read("posts.json"), [ae.ev.INPUTS])
        self.assertIn("禁止重复提交", trial["score"]["error"])
        self.assertFalse(trial["ok"])

    def test_invalid_export_is_not_a_verdict(self):
        class Invalid(ae.OfflineModel):
            def reply(self, body):
                reply = super().reply(body)
                return json.dumps(json.loads(reply) | {"delta": False}) if isinstance(reply, str) else reply

        trial = ae.run_trial(self.browser, "baseline", self.folder, Invalid())
        self.assertFalse(trial["ok"])
        self.assertIsNone(trial["verdict"])
        self.assertIn("无效结论", trial["score"]["error"])

    def test_missed_defect(self):
        class Miss(ae.OfflineModel):
            def reply(self, body):
                reply = super().reply(body)
                return json.dumps(json.loads(reply) | {"verdict": "passed"}) if isinstance(reply, str) else reply

        trial = ae.run_trial(self.browser, "defect", self.folder, Miss())
        self.assertFalse(trial["ok"])
        self.assertEqual(trial["score"]["delta"], 1)
        self.assertEqual(trial["score"]["error"], "业务结论不符")
        self.assertEqual(trial["verdict"], "passed")


class SummaryTests(unittest.TestCase):
    def test_summary_distinguishes_wrong_and_invalid_answers(self):
        def trial(verdict, accepted):
            return dict(verdict=verdict, score=dict(ok=accepted), ok=accepted, elapsed_ms=1)

        summary = ae.summarize(dict(
            baseline=[trial("passed", True), trial("product_defect", False), trial(None, False)],
            defect=[trial("passed", False), trial(None, False), trial("product_defect", True)],
            seed=[trial("passed", True), trial("passed", True), trial("passed", True)],
        ))
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["first_pass_rate"], 2 / 3)
        self.assertEqual(summary["consecutive_pass_rate"], 1 / 3)
        self.assertEqual(summary["false_alarms"], 1)
        self.assertEqual(summary["missed_defects"], 1)
        self.assertEqual(summary["invalid"], 2)


if __name__ == "__main__":
    unittest.main()
