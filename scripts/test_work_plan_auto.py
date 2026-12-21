"""Bound work-plan operations, with real graph checkpoints and offline SSE."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

import test_work_plan_progress as progress
from ai_automate_contro.ai.work_plan import advance_work_plan


def bound_plan(path, tool="validate_plan"):
    return {"summary": "交付检查", "items": [
        {"title": "工具检查", "status": "in_progress", "note": "保留说明",
         "complete_on": {"tool": tool, "plan_path": str(path)}},
        {"title": "人工验收", "status": "pending"},
    ]}


def advanced(plan):
    expected = deepcopy(plan)
    expected["items"][0]["status"] = "completed"
    expected["items"][1]["status"] = "in_progress"
    return expected


class Evidence(unittest.TestCase):
    path = str(Path(__file__).parent / "plan.json")
    args = {"plan_path": path}
    valid = dict(args, ok=True, errors=[])
    quality = dict(args, ok=True, passed=True, severity="pass")
    run_result = dict(args, status="passed", output_dir="output/demo")

    def test_each_tool_advances_once_and_preserves_input(self):
        for tool, result in (("validate_plan", self.valid), ("review_plan_quality", self.quality),
                             ("run_plan", {"ok": True, "result": self.run_result})):
            with self.subTest(tool=tool):
                plan = bound_plan(Path(self.path).parent, tool)
                original = deepcopy(plan)
                updated = advance_work_plan(plan["items"], tool, self.args, result)
                self.assertEqual(plan, original)
                self.assertEqual(updated, advanced(original)["items"])
                self.assertIsNone(advance_work_plan(updated, tool, self.args, result))

    def test_incomplete_or_negative_evidence(self):
        cases = {
            "validate_plan": [dict(self.valid, ok=False), dict(self.valid, errors=["invalid"]),
                              dict(self.args, ok=True)],
            "review_plan_quality": [dict(self.quality, severity="warn"),
                                    dict(self.quality, passed=False), dict(self.args, ok=True, passed=True)],
            "run_plan": [dict(self.run_result, ok=True), {"ok": True, "result": None},
                         *[{"ok": True, "result": dict(self.run_result, **change)}
                           for change in ({"status": "failed"}, {"output_dir": " "},
                                          {"plan_path": "other.json"})]],
        }
        for tool, results in cases.items():
            for result in results:
                with self.subTest(tool=tool, result=result):
                    items = bound_plan(self.path, tool)["items"]
                    self.assertIsNone(advance_work_plan(items, tool, self.args, result))

    def test_all_three_paths_required(self):
        for source in ("binding", "args", "result"):
            for path in ("other.json", None, " ", "bad\0path"):
                with self.subTest(source=source, path=path):
                    items = bound_plan(self.path)["items"]
                    args, result = self.args.copy(), self.valid.copy()
                    objects = {"binding": items[0]["complete_on"], "args": args, "result": result}
                    objects[source]["plan_path"] = path
                    self.assertIsNone(advance_work_plan(items, "validate_plan", args, result))

    def test_only_current_explicit_binding(self):
        item = bound_plan(self.path)["items"][0]
        manual = {"title": "validate_plan", "status": "in_progress"}
        for items in ([], [manual], [dict(item, status="pending")], [dict(item, status="completed")],
                      bound_plan(self.path, "run_plan")["items"]):
            with self.subTest(items=items):
                self.assertIsNone(advance_work_plan(items, "validate_plan", self.args, self.valid))
        self.assertEqual(advance_work_plan([item], "validate_plan", self.args, self.valid),
                         [dict(item, status="completed")])


class AutoProgress(unittest.TestCase):
    # Reuse fixture methods without inheriting or collecting the original tests.
    fixture = progress.WorkPlanProgress
    terminal = fixture.terminal
    send = fixture.send
    turn = fixture.turn
    system_text = fixture.system_text
    tool_messages = fixture.tool_messages
    assert_plan = fixture.assert_plan

    def setUp(self):
        self.fixture.setUp(self)
        plan = bound_plan(self.plan_path.parent)
        goal = dict(objective="检查交付", constraints=[], acceptance=["校验通过"])
        self.bound = dict(plan, goal=dict(goal, status="active", blocker="", evidence=[]))
        self.update = (progress.UPDATE, dict(plan, goal=goal))

    def test_event_followup_and_restore(self):
        self.turn(self.update, self.validate, self.validate)
        expected = advanced(self.bound)
        updates = [e.data for e in self.events if e.kind == "work_plan_updated"]
        self.assertEqual(updates, [self.bound, expected])
        self.assertIn("[in_progress] 工具检查", self.system_text(1))
        self.assertIn("[completed] 工具检查", self.system_text(2))
        self.assertIn("[in_progress] 人工验收", self.system_text(2))
        messages = self.tool_messages("call_1", "call_2", "call_3")
        for content in messages.values():
            self.assertTrue(json.loads(content)["ok"], content)
        self.agent = self.terminal()
        self.turn()
        self.assert_plan(expected, updated=False)
        self.assertIn("[completed] 工具检查", self.system_text(-1))

    def test_cross_turn(self):
        self.turn(self.update)
        self.turn(self.validate)
        self.assertTrue(json.loads(self.tool_messages("call_1", "call_3")["call_3"])["ok"])
        self.assert_plan(self.bound, updated=False)

    def test_parallel_successes(self):
        self.turn(self.update, [self.validate, self.validate])
        self.assert_plan(self.bound)
        for content in self.tool_messages("call_1", "call_2", "extra_1").values():
            self.assertTrue(json.loads(content)["ok"], content)

    def test_failed_validation(self):
        self.plan_path.write_text('{"steps":[{"action":"unknown"}]}', encoding="utf8")
        self.turn(self.update, self.validate)
        self.assert_plan(self.bound)
        result = json.loads(self.tool_messages("call_1", "call_2")["call_2"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])

    def test_approval_resume(self):
        protected = ("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True})
        self.replies = [self.update, protected, self.validate, "done"]
        self.assertTrue(self.agent.ask_once("probe", event_sink=self.events.append)["pending_approval"])
        self.assert_plan(self.bound)
        self.events.clear()
        with self.agent.client_event_sink(self.events.append):
            self.agent.do_reject("skip-patch")
        self.assertFalse(self.agent._current_interrupts())
        messages = self.tool_messages("call_1", "call_2", "call_3")
        self.assertIn("skip-patch", messages["call_2"])
        self.assertTrue(json.loads(messages["call_3"])["ok"])
        self.assert_plan(self.bound, updated=False)


if __name__ == "__main__":
    unittest.main()
