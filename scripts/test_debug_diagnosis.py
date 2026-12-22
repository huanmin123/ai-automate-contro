"""Exercise the registered debug tools against isolated failed runs."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai import debug_fix, terminal_tools
from ai_automate_contro.ai.terminal_tool_registry import call_ai_terminal_tool
from ai_automate_contro.app.cli import run_cli
from ai_automate_contro.debug.failure_diagnosis import _canonical_operations


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")


def attempt(project, workspace, reverse):
    # Vary the order of independent desktop fields across interpreters. No OS desktop actions.
    operations = debug_fix.selected_patch_operations

    def ordered(selected):
        return sorted(operations(selected), key=lambda op: op["path"][-1], reverse=reverse)

    with (patch.object(debug_fix, "selected_patch_operations", ordered),
          patch.object(terminal_tools, "run_debug_plan_tool", return_value={"ok": False}) as run):
        result = call_ai_terminal_tool("propose_debug_fix", project, dict(
            workspace=workspace, apply=True, run_after_apply=True, run_name=f"test-{reverse}"))
        return os.getpid(), result, run.call_count


class DiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.project = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.plan = self.project / "plans/test/plan.json"
        self.run = self.plan.parent / "output/failure"
        self.step = dict(action="wait", type="selector", browser="site", selector="#old", page="main")
        self.error = 'Locator.wait_for: Timeout 900ms exceeded.\nCall log: waiting for locator("#old")'
        self.html = self.run / "failure-html/main.html"
        self.page = self.run / "failure-page-state/main.json"
        self.state = dict(step=3, action="wait", browser="site", page="main", html=str(self.html))

    def tool(self, name, **args):
        return call_ai_terminal_tool(name, self.project, args)

    def fixture(self, desktop=False):
        if desktop:
            steps = [dict(action="open_desktop", name="test", backend="auto"), self.step]
        else:
            steps = [dict(action="open_browser", name="site", timeout_ms=900),
                     dict(action="navigate", browser="site", type="goto", url="data:text/html,<button id='save'>Save</button>"),
                     self.step]
        write(self.plan, dict(name="test", automation_type="desktop" if desktop else "browser", steps=steps))
        fields = dict(step=len(steps), top_level_step=len(steps), action=self.step["action"], error=self.error)
        write(self.run / "events.jsonl", dict(message="step failed", level="ERROR", fields=fields))
        write(self.run / "result.json", dict(status="failed", error=self.error,
                                            plan_path=str(self.plan), output_dir=str(self.run)))
        if not desktop:
            write(self.page, self.state)
            self.html.parent.mkdir(exist_ok=True)
            self.html.write_text('<button id="save">Save</button>', encoding="utf8")
        return self.tool("create_debug_workspace", plan_path=str(self.plan))["workspace"]["root"]

    def fix(self, root, **kwargs):
        args = dict(workspace=root, user_hint="save", apply=True, run_after_apply=True)
        return self.tool("propose_debug_fix", **{**args, **kwargs})

    def blocked(self, root, kind="insufficient_evidence"):
        path = Path(root) / "injected-plan/plan.json"
        before = path.read_bytes()
        with patch.object(terminal_tools, "run_debug_plan_tool") as run:
            result = self.fix(root)
            run.assert_not_called()
        self.assertEqual(result["diagnosis"]["kind"], kind, result)
        self.assertFalse(result["applied"])
        self.assertFalse(result["proposals"])
        self.assertEqual(before, path.read_bytes())
        self.assertFalse(list(Path(root).parent.glob("fix-*.json")))

    def test_real_browser_manual_verification_and_duplicate(self):
        self.fixture()
        original = self.plan.read_bytes()
        with redirect_stdout(StringIO()):
            failure = self.tool_run()
        self.assertFalse(failure["ok"])
        args = dict(plan_path=str(self.plan))
        prepared = self.tool("prepare_failure_debug_workspace", **args)
        self.assertEqual(prepared["analysis"]["diagnosis"]["kind"], "locator", prepared["analysis"])
        root = prepared["workspace"]["root"]
        with redirect_stdout(StringIO()) as stdout:
            code = run_cli(self.project, ["tool", "call", "analyze_latest_run_failure",
                                          "--args-json", json.dumps(args), "--compact"])
        self.assertEqual(code, 0, stdout.getvalue())
        self.assertEqual(json.loads(stdout.getvalue())["diagnosis"], prepared["analysis"]["diagnosis"])
        self.assertFalse(self.fix(root, user_hint="")["applied"])
        self.assertFalse(self.fix(root, apply=False)["applied"])
        self.assertFalse(list(Path(root).parent.glob("fix-*.json")))
        with redirect_stdout(StringIO()):
            first = self.fix(root)
        self.assertTrue(first["debug_run"]["ok"], first)
        self.assertTrue(Path(first["attempt_path"]).is_file())
        self.assertEqual(json.loads((Path(root) / "injected-plan/plan.json").read_bytes())["steps"][2]["selector"], "#save")
        self.assertNotIn("fix-", (Path(root) / "patch.diff").read_text(encoding="utf8"))
        files = [Path(root) / name for name in ("injected-plan/plan.json", "notes.md", "patch.diff")]
        before = [p.stat().st_mtime_ns for p in files]
        duplicate = self.fix(root, run_name="renamed", user_hint="save button")
        self.assertTrue(duplicate["duplicate"])
        self.assertNotIn("debug_run", duplicate)
        self.assertEqual([p.stat().st_mtime_ns for p in files], before)
        with redirect_stdout(StringIO()):
            manual = self.tool("run_debug_plan", workspace=root)
        self.assertTrue(manual["ok"], manual)
        self.assertNotEqual(first["debug_run"]["run_id"], manual["run_id"])
        self.assertEqual(self.plan.read_bytes(), original)

    def tool_run(self):
        return call_ai_terminal_tool("run_plan", self.project, dict(plan_path=str(self.plan)), allow_run_plan=True)

    def test_business_mismatch_and_wrong_error(self):
        self.step.update(action="assert", type="text", expected="approved")
        self.error = "Text assertion failed. mode=equals, expected='approved', actual='rejected'"
        root = self.fixture()
        self.blocked(root, "business_mismatch")
        self.assertEqual(json.loads(self.plan.read_bytes())["steps"][-1]["expected"], "approved")
        self.error = "selector timeout"
        self.blocked(self.fixture())

    def test_wrong_page_session_step_and_ambiguous_current_page(self):
        root = self.fixture()
        for key, value in (("step", 1), ("action", "element"), ("browser", "other"), ("page", "popup")):
            with self.subTest(key=key):
                write(self.page, {**self.state, key: value})
                self.blocked(root)
        write(self.page, self.state)
        other = self.html.with_name("other.html")
        other.write_text('<button id="wrong">Save</button>', encoding="utf8")
        write(self.page.with_name("other.json"), dict(self.state, page="other", html=str(other)))
        self.assertEqual([p["to"] for p in self.fix(root, apply=False)["proposals"]], ["#save"])
        del self.step["page"]
        self.blocked(self.fixture())

    def test_conflicting_selector_frame_and_missing_dom(self):
        self.step["selector"] = "#different"
        self.blocked(self.fixture())
        self.step.update(selector="#old", frame_selector="#frame")
        self.blocked(self.fixture())
        del self.step["frame_selector"]
        root = self.fixture()
        write(self.page, dict(self.state, html=""))
        self.blocked(root)

    def test_prefix_and_unresolved_platform_target(self):
        original_error = self.error
        self.error = self.error.replace("#old", "#old2")
        self.blocked(self.fixture())
        self.error = original_error
        self.step["platform_overrides"] = {"windows": {"page": "popup"}}
        self.blocked(self.fixture())
        self.step["platform_overrides"] = {"windows": {"description": "wait"}}
        self.assertTrue(self.fix(self.fixture(), apply=False)["ok"])

    def test_unseen_competitor_after_summary_limit(self):
        root = self.fixture()
        self.html.write_text('<button id="save">Save</button>' + '<button>other</button>' * 79
                             + '<button id="save-alt">Save</button>', encoding="utf8")
        with patch.object(terminal_tools, "run_debug_plan_tool") as run:
            result = self.fix(root)
        self.assertEqual(len(result["proposals"]), 2, result)
        self.assertFalse(result["auto_apply_gate"]["ok"])
        self.assertFalse(result["applied"])
        run.assert_not_called()

    def test_hard_linked_output_cannot_mutate_original(self):
        for filename in ("notes.md", "patch.diff"):
            with self.subTest(filename=filename):
                root = Path(self.fixture())
                original = self.plan.read_bytes()
                target = root / filename
                target.unlink()
                target.hardlink_to(self.plan)
                with patch.object(terminal_tools, "run_debug_plan_tool") as run:
                    result = self.fix(str(root))
                self.assertEqual(self.plan.read_bytes(), original)
                self.assertFalse(result["applied"])
                self.assertFalse(list(root.parent.glob("fix-*.json")))
                run.assert_not_called()
                target.unlink()

    def test_failed_validation_and_new_evidence(self):
        root = self.fixture()
        with (patch.object(terminal_tools, "validate_debug_plan_tool", return_value={"ok": False}),
              patch.object(terminal_tools, "run_debug_plan_tool") as run):
            self.assertFalse(self.fix(root)["debug_run"]["ok"])
            self.assertTrue(self.fix(root)["duplicate"])
            run.assert_not_called()
        self.html.write_text('<button id="save">Save changes</button><button id="cancel">Cancel</button>', encoding="utf8")
        with patch.object(terminal_tools, "run_debug_plan_tool", return_value={"ok": False, "error": "nested"}) as run:
            self.assertEqual(self.fix(root)["debug_run"]["error"], "nested")
            self.assertTrue(self.fix(root)["duplicate"])
            self.assertEqual(self.fix(root, user_hint="cancel")["selected"]["to"], "#cancel")
            self.assertEqual(run.call_count, 2)

    def test_drift_and_interruption(self):
        root = self.fixture()
        original = self.plan.read_bytes()
        self.plan.write_bytes(original + b" ")
        result = self.fix(root)
        self.assertFalse(result["applied"])
        self.assertIn("source-copy", result["reason"])
        self.plan.write_bytes(original)
        with patch.object(terminal_tools, "patch_debug_workspace_json_tool", side_effect=OSError("write interrupted")):
            with self.assertRaisesRegex(OSError, "write interrupted"):
                self.fix(root)
        self.assertTrue(self.fix(root)["duplicate"])

    def desktop_fixture(self):
        self.step = dict(action="desktop_assert", type="element", desktop="test", title_contains="editor",
                         automation_id="old", expected="required")
        self.error = "桌面控件断言失败：state=exists query={'title_contains': 'editor'} locator={'automation_id': 'old'}"
        root = self.fixture(desktop=True)
        state = self.run / "failure-desktop-state/editor.json"
        hint = dict(locator=dict(automation_id="new", control_type="Edit"), stability="high", unique=True)
        near = dict(score=90, element=dict(selector_hints=[hint]))
        scene = dict(step=2, action="desktop_assert", desktop="test", error=self.error,
                     diagnostics=dict(element=dict(window_query={"title_contains": "editor"},
                                                   locator={"automation_id": "old"}, match_count=0, near_matches=[near])))
        return root, state, scene

    def test_desktop_needs_consistent_window_locator_and_zero_hits(self):
        root, state, scene = self.desktop_fixture()
        evidence = scene["diagnostics"]["element"]
        for change in ({"window_query": {"title_contains": "wrong"}}, {"window_query": {}},
                       {"match_count": False}, {"match_count": "bad"}, {"match_count": None}):
            with self.subTest(change=change):
                current = dict(evidence, **change)
                if current["match_count"] is None:
                    del current["match_count"]
                write(state, dict(scene, diagnostics=dict(element=current)))
                self.blocked(root)
        self.step["control_type"] = "Edit"
        write(state, scene)
        self.blocked(self.fixture(desktop=True))
        del self.step["control_type"]
        write(state, dict(scene, diagnostics=dict(element=evidence, window=dict(query={"title": "elsewhere"}))))
        self.blocked(self.fixture(desktop=True))
        self.step["platform_overrides"] = {"windows": {"desktop": "other"}}
        write(state, scene)
        self.blocked(self.fixture(desktop=True))
        del self.step["platform_overrides"]
        self.error = "等待桌面控件超时：state=exists locator={'automation_id': 'old'} matches=1 diagnostics={}"
        write(state, dict(scene, error=self.error))
        self.blocked(self.fixture(desktop=True))

    def test_desktop_window_must_match_complete_query(self):
        self.step = dict(action="desktop_assert", type="window", desktop="test",
                         title_contains="editor", process_name="app")
        self.error = "桌面窗口断言失败：state=exists query={'title_contains': 'editor', 'process_name': 'app'}"
        root = self.fixture(desktop=True)
        state = self.run / "failure-desktop-state/editor.json"
        near = dict(score=90, window=dict(title="Editor", process_name="app"))
        window = dict(query={"title_contains": "editor"}, match_count=0, near_matches=[near])
        scene = dict(step=2, action="desktop_assert", desktop="test", error=self.error,
                     diagnostics=dict(window=window))
        write(state, scene)
        self.blocked(root)
        window["query"]["process_name"] = "app"
        write(state, scene)
        self.assertTrue(self.fix(root, apply=False)["proposals"])

    def test_desktop_evidence_and_cross_process_attempt(self):
        root, state, scene = self.desktop_fixture()
        for key, value in (("step", 4), ("desktop", "other"), ("action", "desktop_element")):
            write(state, {**scene, key: value})
            self.blocked(root)
        self.error = "桌面控件文本断言失败：mode=equals expected='required' actual='wrong'"
        write(state, dict(scene, error=self.error))
        self.blocked(self.fixture(desktop=True), "business_mismatch")
        self.error = scene["error"]
        write(state, scene)
        second = self.fixture(desktop=True)
        with ProcessPoolExecutor(max_workers=1) as left, ProcessPoolExecutor(max_workers=1) as right:
            futures = [left.submit(attempt, self.project, root, False),
                       right.submit(attempt, self.project, second, True)]
            results = [future.result(timeout=60) for future in futures]
        self.assertNotEqual(results[0][0], results[1][0])
        self.assertEqual(sum(item["applied"] for _, item, _ in results), 1, results)
        self.assertEqual(sum(bool(item.get("duplicate")) for _, item, _ in results), 1)
        self.assertEqual(sum(calls for _, _, calls in results), 1, results)
        self.assertEqual(len(list(Path(root).parent.glob("fix-*.json"))), 1)
        for workspace in (root, second):
            step = json.loads((Path(workspace) / "injected-plan/plan.json").read_bytes())["steps"][1]
            self.assertEqual(step["expected"], "required")

    def test_dependent_operations_keep_order(self):
        first = dict(op="replace", path=["steps", 1, "selector"], value="#first")
        last = dict(first, value="#last")
        self.assertNotEqual(_canonical_operations([first, last]), _canonical_operations([last, first]))

    def test_failure_variable_snapshots_exposed(self):
        self.fixture()
        snapshot = self.run / "failure-variables/step-3-wait.json"
        write(snapshot, dict(step=3, action="wait", step_name="下单", variables={"order": "ORD-1"}))
        result = json.loads((self.run / "result.json").read_bytes())
        result["failure_variables"] = [str(snapshot.resolve())]
        write(self.run / "result.json", result)
        analysis = self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        self.assertTrue(analysis["ok"], analysis)
        self.assertEqual(analysis["failure_variables"], [str(snapshot.resolve())])
        self.assertEqual(analysis["variable_snapshots"], [{
            "path": str(snapshot.resolve()),
            "step": 3,
            "action": "wait",
            "step_name": "下单",
            "variables": {"order": "ORD-1"},
        }])
        self.assertTrue(any("variable_snapshots" in hint for hint in analysis["hints"]), analysis["hints"])

    def test_failure_variables_missing_has_no_snapshot_hint(self):
        self.fixture()
        analysis = self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        self.assertEqual(analysis["failure_variables"], [])
        self.assertEqual(analysis["variable_snapshots"], [])
        self.assertFalse(any("variable_snapshots" in hint for hint in analysis["hints"]), analysis["hints"])

    def test_failure_variables_prioritize_failed_step_and_limit_five(self):
        self.fixture()
        for number in range(1, 7):
            write(
                self.run / f"failure-variables/step-{number:03d}-wait.json",
                dict(step=number, action="wait", step_name=f"步骤{number}", variables={"order": f"ORD-{number}"}),
            )
        analysis = self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        self.assertEqual(len(analysis["failure_variables"]), 6)
        self.assertEqual([item["step"] for item in analysis["variable_snapshots"]], [3, 1, 2, 4, 5])
        self.assertEqual(analysis["variable_snapshots"][0]["variables"], {"order": "ORD-3"})
        write(
            self.run / "events.jsonl",
            dict(message="step failed", level="ERROR",
                 fields=dict(step=6, top_level_step=6, action="wait", error=self.error)),
        )
        later = self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        self.assertEqual([item["step"] for item in later["variable_snapshots"]], [6, 1, 2, 3, 4])
        self.assertEqual(later["variable_snapshots"][0]["variables"], {"order": "ORD-6"})

    def test_corrupted_variable_snapshot_reports_path(self):
        self.fixture()
        snapshot = self.run / "failure-variables/step-3-wait.json"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text("{broken", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "变量快照无法解析") as caught:
            self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        self.assertIn(str(snapshot.resolve()), str(caught.exception))

    def test_unmatched_error_keeps_generic_hint(self):
        self.error = "变量未定义：missing"
        self.fixture()
        analysis = self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        hints = analysis["hints"]
        self.assertTrue(any("No specific heuristic matched" in hint for hint in hints), hints)
        self.assertFalse(any("variable_snapshots" in hint for hint in hints), hints)
        write(self.run / "failure-variables/step-3-wait.json",
              dict(step=3, action="wait", step_name="", variables={"missing": None}))
        analysis = self.tool("analyze_latest_run_failure", plan_path=str(self.plan))
        hints = analysis["hints"]
        self.assertTrue(any("variable_snapshots" in hint for hint in hints), hints)
        self.assertTrue(any("No specific heuristic matched" in hint for hint in hints), hints)


if __name__ == "__main__":
    unittest.main()
