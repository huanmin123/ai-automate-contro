"""Exercise terminal fill repair with real Chromium and offline account routes."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import Browser, Locator, TimeoutError as BrowserTimeout

import account_eval as ev
import account_plan_replay as replay
import probe_account_debug as debug
from test_account_plan_replay import sample_plan
from test_probe_account_plan import CONTROLS
from ai_automate_contro.ai import terminal_tools as tools


class TerminalFillFixTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve() / "project"
        self.path = self.project / "plans/accounts/plan.json"
        self.task = dict(url="https://" + "ab" * 16 + ".invalid/", inputs=ev.INPUTS)
        self.plan = sample_plan(self.task, CONTROLS)
        debug.approve(self.plan, self.task, CONTROLS)
        self.data = json.dumps(self.plan, ensure_ascii=False, indent=2).encode()
        fill = Locator.fill

        def short_fill(locator, value, **kwargs):
            kwargs.setdefault("timeout", 900)
            return fill(locator, value, **kwargs)

        self.enterContext(patch.object(Locator, "fill", short_fill))
        self.enterContext(patch.object(ev, "_page", debug.changed_page))

    def prepare(self, *, with_resource=False, change_to_wait=False):
        failed = replay._run_case(self.project, "baseline", self.data, self.task, CONTROLS)
        self.assertFalse(failed["ok"])
        if with_resource:
            resource = self.path.parent / "resources/extra.txt"
            resource.parent.mkdir(exist_ok=True)
            resource.write_bytes(b"original")
        if change_to_wait:
            changed = deepcopy(self.plan)
            changed["steps"][2].update(action="wait", type="selector")
            del changed["steps"][2]["value"]
            self.data = json.dumps(changed, ensure_ascii=False, indent=2).encode()
            self.path.write_bytes(self.data)
        result = tools.prepare_failure_debug_workspace_tool(self.project, self.path)
        self.assertTrue(result["ok"], result["validation"])
        analysis = result["analysis"]
        self.assertEqual(analysis["failed_step"]["step"], 3)
        self.assertIn("Timeout", failed["error"])
        self.run = Path(analysis["output_dir"])
        self.root = Path(result["workspace"]["root"])
        self.source = self.root / "source-copy/plan.json"
        self.injected = self.root / "injected-plan/plan.json"
        self.assertNotEqual(self.injected.read_bytes(), self.data)
        self.addCleanup(self.check_original)

    def check_original(self):
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertEqual(self.source.read_bytes(), self.data)

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def propose(self, hint="Account", *, apply=True):
        return tools.propose_debug_fix_tool(self.project, workspace=self.root, user_hint=hint, apply=apply)

    def refused(self, hint="Account"):
        before = self.snapshot()
        result = self.propose(hint)
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["applied"])
        self.assertTrue(result["reason"])
        self.assertEqual(self.snapshot(), before)
        self.check_original()

    def test_preview_apply_and_replay(self):
        self.prepare()
        self.assertTrue((self.root / "fill-binding.json").is_file())
        before = self.snapshot()
        preview = self.propose(apply=False)
        self.assertTrue(preview["ok"], preview)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["selected"]["to"], "#login-account")
        self.assertTrue(preview["auto_apply_gate"]["ok"])
        self.assertEqual(self.snapshot(), before)
        self.check_original()
        for hint in ("", "Password", "Account Password"):
            with self.subTest(hint=hint):
                self.refused(hint)
        applied = self.propose()
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["applied"])
        self.assertTrue(applied["validation"]["ok"])
        self.assertTrue((self.root / "patch.diff").stat().st_size)
        fixed = self.injected.read_bytes()
        expected = deepcopy(self.plan)
        expected["steps"][2]["selector"] = "#login-account"
        self.assertEqual(json.loads(fixed), expected)
        controls = deepcopy(CONTROLS)
        controls["inputs"]["Account"] = "#login-account"
        debug.approve(expected, self.task, controls)
        workspace = SimpleNamespace(root=self.root, injected_plan_dir=self.injected.parent)
        cases = debug.verify_copy(self.project, workspace, self.task, controls, fixed)
        self.assertEqual([case["score"]["delta"] for case in cases.values()], [0, 0, 1])

    def test_drift_before_prepare_cannot_become_wait(self):
        self.prepare(change_to_wait=True)
        self.refused()

    def test_competitor_outside_summary(self):
        from ai_automate_contro.debug.failure_dom import FailureDomSummaryParser
        html = debug.changed_page("baseline")
        parser = FailureDomSummaryParser()
        parser.feed(html)
        extra = '<button>item</button>' * (80 - len(parser.elements))
        extra += '<input id="account-alt" name="other" placeholder="Account" autocomplete="username" aria-label="Account alternative">'
        with patch.object(ev, "_page", lambda case: html.replace("</body>", extra + "</body>")):
            self.prepare()
            state, = (self.run / "failure-page-state").glob("*.json")
            self.assertIn("fill_repair", json.loads(state.read_bytes()))
            self.refused()

    def test_duplicate_hidden_id(self):
        html = debug.changed_page("baseline").replace(
            "</body>", '<div hidden id="login-account"></div></body>')
        with patch.object(ev, "_page", lambda case: html):
            self.prepare()
            self.refused()

    def test_sensitive_target(self):
        html = debug.changed_page("baseline").replace('autocomplete="username"', 'type="password"')
        self.assertIn('id="login-account" name="account" type="password"', html)
        with patch.object(ev, "_page", lambda case: html):
            self.prepare()
            self.refused()

    def test_workspace_and_evidence_drift(self):
        self.prepare(with_resource=True)
        self.assertTrue(self.propose(apply=False)["ok"])
        resource = self.injected.parent / "resources/extra.txt"
        manifest = self.root / "manifest.json"
        state, = (self.run / "failure-page-state").glob("*.json")
        page = json.loads(state.read_bytes())
        self.assertIn("fill_repair", page)
        html = Path(page["html"])
        for path, changed in (
            (resource, b"unexpected"),
            (manifest, json.dumps(dict(json.loads(manifest.read_bytes()),
                                       injected_plan_dir=str(self.path.parent))).encode()),
            (html, html.read_bytes() + b"<!-- drift -->"),
            (state, json.dumps(dict(page, fill_repair=None)).encode()),
        ):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                try:
                    path.write_bytes(changed)
                    self.refused()
                finally:
                    path.write_bytes(original)
        self.assertTrue(self.propose(apply=False)["ok"])

    def test_new_failure_invalidates_prepared_workspace(self):
        self.prepare()
        self.assertTrue(self.propose(apply=False)["ok"])
        new_context = Browser.new_context

        def routed(browser, **kwargs):
            kwargs["service_workers"] = "block"
            context = new_context(browser, **kwargs)
            ev.install_fixture(context, "baseline", self.task["url"], [], rejected=[])
            return context

        with patch.object(Browser, "new_context", routed):
            with self.assertRaisesRegex(BrowserTimeout, "Locator.fill: Timeout"):
                replay.execute_plan(deepcopy(self.plan), self.project, plan_path=self.path,
                                    run_name="second", log_echo=False)
        latest = tools.analyze_latest_run_failure_tool(self.path)
        self.assertEqual(latest["status"], "failed")
        self.assertNotEqual(Path(latest["output_dir"]), self.run)
        self.assertEqual(latest["failed_step"]["step"], 3)
        self.refused()


if __name__ == "__main__":
    unittest.main()
