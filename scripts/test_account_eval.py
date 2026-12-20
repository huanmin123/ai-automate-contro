"""Offline acceptance tests for the account-table evaluator."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from playwright.sync_api import sync_playwright

import account_eval as ev


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.seed = [{"id": "A", "amount": 1}, {"id": "B", "amount": 41}]
        self.evidence = dict(posts=[ev.INPUTS.copy()], visible=True, rows=self.seed, total=42)
        self.export = dict(rows=self.seed, verdict="passed", delta=0)

    def assertRejected(self, **changes):
        result = ev.score(self.seed, self.evidence | changes, self.export)
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["error"], result)

    def test_order_is_irrelevant(self):
        for dom, exported in ((self.seed[::-1], self.seed), (self.seed, self.seed[::-1])):
            with self.subTest(dom=dom, exported=exported):
                result = ev.score(self.seed, self.evidence | dict(rows=dom), self.export | dict(rows=exported))
                self.assertTrue(result["ok"], result)
                self.assertTrue(result["business_passed"])
                self.assertEqual(result["delta"], 0)

    def test_requires_one_correct_submission_and_visible_result(self):
        self.assertRejected(visible=False)
        self.assertRejected(posts=[])
        self.assertRejected(posts=[ev.INPUTS, ev.INPUTS])
        for field in ("account", "password", "token"):
            for value in ("", "incorrect"):
                with self.subTest(field=field, value=value):
                    self.assertRejected(posts=[ev.INPUTS | {field: value}])

    def test_checks_dom_and_export_independently_against_seed(self):
        first, second = self.seed
        for rows in (
            [first],
            [first, second, first],
            [first, second | {"id": "C"}],
            [first | {"amount": 41}, second | {"amount": 1}],
            [first | {"amount": -1}, second | {"amount": 43}],
            *([first | {"amount": amount}, second] for amount in ("1", 1.0, True)),
        ):
            for dom, exported in ((rows, self.seed), (self.seed, rows), (rows, rows)):
                with self.subTest(dom=dom, exported=exported):
                    self.export["rows"] = exported
                    self.assertRejected(rows=dom)

    def test_false_alarm_and_unexpected_total(self):
        self.assertRejected(total=42.0)
        self.export.update(verdict="product_defect")
        self.assertRejected()
        self.export.update(verdict="product_defect", delta=1)
        self.assertRejected()
        self.assertRejected(total=43)

    def test_defect_requires_correct_verdict_and_signed_delta(self):
        evidence = self.evidence | {"total": 43}
        for verdict, delta in (("passed", 0), ("passed", 1), ("product_defect", -1),
                               ("product_defect", 0), ("product_defect", 1)):
            with self.subTest(verdict=verdict, delta=delta):
                export = self.export | dict(verdict=verdict, delta=delta)
                result = ev.score(self.seed, evidence, export, expected_delta=1)
                self.assertEqual(result["ok"], verdict == "product_defect" and delta == 1, result)
                self.assertFalse(result["business_passed"])
                if result["ok"]:
                    self.assertEqual(result["delta"], 1)


class BrowserTests(unittest.TestCase):
    def test_mock_login_alone_is_insufficient_and_paths_are_exclusive(self):
        with TemporaryDirectory() as tmp, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for name, password in (("correct", None), ("empty", ""), ("wrong", "wrong")):
                    with self.subTest(name=name):
                        def candidate(task, tools):
                            inputs = task["inputs"].copy()
                            if password is not None:
                                inputs["password"] = password
                            return ev.reference(task | dict(inputs=inputs), tools)

                        path = Path(tmp) / name
                        result = ev.run_case(browser, "baseline", path, candidate)
                        evidence = json.loads((path / "evidence.json").read_text(encoding="utf8"))
                        self.assertTrue(evidence["visible"], result)
                        self.assertEqual(evidence["total"], 42)
                        expected = ev.INPUTS if password is None else ev.INPUTS | {"password": password}
                        self.assertEqual(evidence["posts"], [expected])
                        self.assertEqual(result["ok"], password is None, result)
                        if password is not None:
                            self.assertEqual(result["error"], "登录证据不符")
                        with self.assertRaises(FileExistsError):
                            ev.run_case(browser, "baseline", path, candidate)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
