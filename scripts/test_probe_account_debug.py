"""Real Chromium, real debug tools, offline SSE responses."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from playwright.sync_api import Locator

import account_agent_eval as ae
import probe_account_debug as debug
from test_account_plan_replay import sample_plan
from test_probe_account_plan import CONTROLS


class DebugTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "trial"
        self.task = dict(url="https://" + "ab" * 16 + ".invalid/", inputs=ae.ev.INPUTS)
        plan = sample_plan(self.task, CONTROLS)
        plan["steps"].insert(2, dict(action="wait", type="selector", selector="#account",
                                      browser="site", description="等待账户框"))
        self.data = json.dumps(plan, ensure_ascii=False, indent=2).encode()
        self.model = ae.OfflineModel()
        self.answer = dict(selector="#login-account", steps=[3, 4])
        self.model.reply = lambda body: json.dumps(self.answer)
        self.truncate = False

        def send(client, request, **kwargs):
            response = self.model.send(request, **kwargs)
            if self.truncate:
                return httpx.Response(200, request=request, headers=response.headers,
                                      content=response.content.replace(b'"stop"', b'"length"'))
            return response

        self.enterContext(patch.object(httpx.Client, "send", send))
        wait = Locator.wait_for

        def short_wait(locator, **kwargs):
            kwargs.setdefault("timeout", 900)
            return wait(locator, **kwargs)

        self.enterContext(patch.object(Locator, "wait_for", short_wait))

    def probe(self, hint="Account"):
        return debug.probe("debug-offline-sentinel", self.root, self.data, self.task, CONTROLS, hint=hint)

    def test_verified_debug_copy(self):
        result = self.probe()
        diff = Path(result["patch"])
        self.assertTrue(result["ok"])
        self.assertFalse(result["applied"])
        self.assertEqual([v["score"]["delta"] for v in result["cases"].values()], [0, 0, 1])
        self.assertEqual(diff.read_text(encoding="utf8").count('"#login-account"'), 2)
        self.assertEqual((self.root / "original/plans/accounts/plan.json").read_bytes(), self.data)
        self.assertEqual((diff.parent / "source-copy/plan.json").read_bytes(), self.data)
        fixed = (diff.parent / "injected-plan/plan.json").read_bytes()
        self.assertTrue((diff.parent / "injected-plan/output/json/accounts.json").is_file())
        self.assertEqual(fixed, self.data.replace(b'"#account"', b'"#login-account"'))
        for case in ("seed", "defect"):
            self.assertEqual((diff.parent / "verification" / case / "plans/accounts/plan.json").read_bytes(), fixed)
        request, = self.model.requests
        self.assertNotIn("tools", request)
        payload = json.loads(request["messages"][1]["content"])
        self.assertEqual(set(payload), {"target", "failure", "old_selector", "steps", "inputs"})
        self.assertNotIn(str(self.root), str(payload))
        for value in self.task["inputs"].values():
            self.assertNotIn(value, str(payload))

    def refused(self, message, calls=0, hint="Account"):
        with self.assertRaisesRegex(ValueError, message):
            self.probe(hint)
        self.assertEqual(len(self.model.requests), calls)
        self.assertFalse((self.root / "report.json").exists())
        self.assertFalse(any(path.stat().st_size for path in self.root.rglob("patch.diff")))

    def direct_fill(self):
        self.data = json.dumps(sample_plan(self.task, CONTROLS), ensure_ascii=False, indent=2).encode()
        self.answer["steps"] = [3]
        fill = Locator.fill

        def short_fill(locator, value, **kwargs):
            kwargs.setdefault("timeout", 900)
            return fill(locator, value, **kwargs)

        self.enterContext(patch.object(Locator, "fill", short_fill))

    def test_direct_fill_copy_only(self):
        self.direct_fill()
        result = self.probe()
        self.assertFalse(result["applied"])
        self.assertEqual([v["score"]["delta"] for v in result["cases"].values()], [0, 0, 1])
        diff = Path(result["patch"])
        self.assertEqual((diff.parent / "injected-plan/plan.json").read_bytes(),
                         self.data.replace(b'"#account"', b'"#login-account"'))
        self.assertEqual(len(self.model.requests), 1)
        self.assertEqual(debug.build_debug_fix_proposals(
            {"plan_context": {"step_number": 3}, "dom_summaries": [
                {"elements": [{"tag": "input", "selector_hint": "#login-account"}]}]},
            diff.parent / "source-copy/plan.json", user_hint="Account"), [])

    def test_direct_extra_step(self):
        self.direct_fill()
        self.answer["steps"] = [3, 4]
        self.refused("模型定位或步骤不符", 1)

    def test_direct_duplicate_id(self):
        self.direct_fill()
        self.check_duplicate_id()

    def test_no_hint(self):
        self.refused("明确", hint="")

    def test_ambiguous_id(self):
        self.check_duplicate_id()

    def check_duplicate_id(self):
        original = debug.changed_page
        with patch.object(debug, "changed_page", lambda case: original(case).replace(
                "</body>", '<div hidden id="login-account"></div></body>')):
            self.refused("ID 不唯一")

    def test_wrong_error(self):
        with patch.object(Locator, "wait_for", side_effect=RuntimeError("unrelated")):
            self.refused("不是本次账户定位超时")

    def test_stale_analysis(self):
        original = debug.analyze_latest_run_failure_tool

        def stale(*args, **kwargs):
            return dict(original(*args, **kwargs), output_dir=str(self.root / "previous"))

        with patch.object(debug, "analyze_latest_run_failure_tool", stale):
            self.refused("本次失败证据")

    def test_mismatched_html(self):
        original = debug.observe_failure
        with patch.object(debug, "observe_failure", lambda *a, **k: dict(original(*a, **k), html_sha256="stale")):
            self.refused("HTML")

    def test_missing_fill(self):
        self.answer["steps"] = [3]
        self.refused("模型定位或步骤不符", 1)

    def test_wrong_selector(self):
        self.answer["selector"] = "#password"
        self.refused("模型定位或步骤不符", 1)

    def test_truncated(self):
        self.truncate = True
        self.refused(".", 1)

    def test_defect_not_reproduced(self):
        original = debug.changed_page
        with patch.object(debug, "changed_page", lambda case: original("baseline" if case == "defect" else case)):
            self.refused("页面与预设场景不符", 1)


if __name__ == "__main__":
    unittest.main()
