"""Check model tool discovery and execution boundaries through offline SSE turns."""
from dataclasses import replace
import json
import unittest
from unittest.mock import create_autospec, patch

import test_context_budget as budget
import test_work_plan_progress as progress
from ai_automate_contro.ai.terminal_tool_registry import AI_TERMINAL_TOOL_SPECS as SPECS


ORDER = ("core", "browser", "desktop", "plan", "execution", "debug", "evidence", "schedule")
DEFAULT = ("plan", "execution")
DISCOVERY = (progress.UPDATE, dict(progress.PLAN, goal={
    "objective": "检查工具组切换", "acceptance": ["仅选中执行线可探测"],
}))


def choose(*groups):
    return "select_tool_groups", {"groups": list(groups)}


def expected_names(groups):
    return [name for group in ORDER if group == "core" or group in groups
            for name, spec in SPECS.items() if spec.group == group and spec.model_discoverable]


class ToolGroups(unittest.TestCase):
    send = progress.WorkPlanProgress.send
    turn = progress.WorkPlanProgress.turn
    terminal = budget.ContextBudgetIntegration.terminal
    seed = budget.ContextBudgetIntegration.seed
    last = budget.ContextBudgetIntegration.last

    def setUp(self):
        progress.WorkPlanProgress.setUp(self)
        self.expected_calls = {}
        # Keep real schema checks and gates, but never reach the machine on regression.
        for name in ("inspect_web_page", "inspect_desktop", "run_plan", "run_schedule_now",
                     "apply_debug_patch_after_approval"):
            spec = SPECS[name]
            stub = create_autospec(spec.handler, side_effect=AssertionError(name))
            self.enterContext(patch.dict(SPECS, {name: replace(spec, handler=stub)}))
            self.addCleanup(lambda n=name, s=stub: self.assertEqual(s.call_count, self.expected_calls.get(n, 0), n))

    def assert_request(self, groups, index=-1):
        tools = self.sent[index]["tools"]
        self.assertEqual([t["function"]["name"] for t in tools], expected_names(groups))
        self.assertNotIn("run_schedule_now", expected_names(groups))
        if index == -1:
            system, estimated = self.agent.summary_middleware.request_inputs(self.agent._context_state())
            self.assertEqual([t.name for t in estimated], expected_names(groups))
            estimate = self.agent.context_budget.estimate(system, estimated, [])
            self.assertEqual(self.last(self.agent)["tool_tokens"], estimate.tool_tokens)

    def receipt(self, call_id):
        message, = [m for m in self.sent[-1]["messages"] if m.get("tool_call_id") == call_id]
        return json.loads(message["content"])

    def test_catalog_and_order(self):
        self.assertEqual({s.group for s in SPECS.values()}, set(ORDER))
        self.assertEqual([n for n, s in SPECS.items() if not s.model_discoverable], ["run_schedule_now"])
        groups = ("desktop", "plan", "execution", "debug", "evidence", "schedule")
        self.turn(choose(*reversed(groups)), choose("browser", "plan"))
        self.assert_request(DEFAULT, 0)
        self.assert_request(groups, 1)
        self.assert_request(("browser", "plan"))
        for index, selected in enumerate((groups, ("browser", "plan")), 1):
            self.assertEqual(self.receipt(f"call_{index}"),
                             {"ok": True, "groups": list(selected), "tools": expected_names(selected)})
        selector, = [t["function"] for t in self.sent[0]["tools"] if t["function"]["name"] == "select_tool_groups"]
        self.assertEqual(selector["parameters"]["properties"]["groups"]["items"]["enum"], list(ORDER[1:]))

    def test_batch_uses_previous_groups(self):
        self.turn(DISCOVERY, [choose("browser", "plan"), ("inspect_web_page", {"url": "https://offline.invalid"})],
                  ("inspect_desktop", {}))
        self.assert_request(DEFAULT, 0)
        self.assert_request(("browser", "plan"), 2)
        self.assert_request(("browser", "plan"))
        for call, group in (("extra_1", "browser"), ("call_3", "desktop")):
            self.assertIn(group, self.receipt(call)["error"])

    def test_visible_inspections_follow_switch_without_reusing_previous_line(self):
        web = SPECS["inspect_web_page"].handler
        desktop = SPECS["inspect_desktop"].handler
        self.expected_calls = {"inspect_web_page": 1, "inspect_desktop": 1}
        web.side_effect = desktop.side_effect = None
        web.return_value = {"ok": True, "source": "fixture-web"}
        desktop.return_value = {"ok": True, "source": "fixture-desktop"}
        self.turn([choose("browser"), DISCOVERY],
                  ("inspect_web_page", {"url": "https://offline.invalid"}), choose("desktop"),
                  ("inspect_desktop", {}), ("inspect_web_page", {"url": "https://offline.invalid"}))
        self.assert_request(("browser",), 1)
        self.assert_request(("desktop",))
        self.assertEqual(self.receipt("call_2")["source"], "fixture-web")
        self.assertEqual(self.receipt("call_4")["source"], "fixture-desktop")
        self.assertFalse(self.receipt("call_5")["ok"])
        self.assertEqual(self.agent._work_plan_state(), dict(progress.PLAN, goal=dict(
            DISCOVERY[1]["goal"], constraints=[], status="active", blocker="", evidence=[])))

    def test_invalid_and_conflicting_selections_preserve_state(self):
        self.turn(choose("debug"), choose("core"), choose("wrong"), choose("plan", "plan"),
                  choose("browser", "desktop"), ("select_tool_groups", {}), [choose(), choose("plan")])
        for i in range(2, 8):
            self.assert_request(("debug",), i)
            self.assertFalse(self.receipt(f"call_{i}")["ok"])
        self.assertFalse(self.receipt("extra_1")["ok"])
        self.assertEqual(self.agent._context_state()["active_tool_groups"], ["debug"])

    def test_hidden_run_and_immediate_schedule_and_unknown(self):
        self.turn([choose("schedule"), DISCOVERY], ("run_plan", {"plan_path": str(self.plan_path)}),
                  ("run_schedule_now", {"schedule_id": "demo"}), ("unknown_tool", {}))
        self.assert_request(("schedule",), 1)
        self.assertIn("review_plan_quality", self.receipt("call_2")["error"])
        self.assertIn("cplan schedule run-now", self.receipt("call_3")["error"])
        error = self.receipt("call_4")["error"]
        self.assertIn("select_tool_groups", error)
        self.assertNotIn("inspect_web_page", error)
        self.assertNotIn("run_schedule_now", error)

    def test_hidden_patch_still_needs_approval(self):
        self.replies = [choose(), ("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True}),
                        "done"]
        self.assertTrue(self.agent.ask_once("probe")["pending_approval"])
        with self.agent.client_event_sink(self.events.append):
            self.agent.do_reject("skip-patch")
        self.assertFalse(self.agent._current_interrupts())
        self.assert_request((), 1)
        self.assert_request(())
        self.assertIn("skip-patch", str(self.sent[-1]["messages"][-1]["content"]))

    def test_empty_selection_survives_reopen_and_compression(self):
        self.turn(choose())
        self.assert_request(())
        self.agent.close()
        self.agent = self.terminal()
        self.turn()
        self.assert_request(())
        self.seed(self.agent)
        self.replies = ["compressed history", "done"]
        self.assertEqual(self.agent.ask_once("next")["assistant_message"], "done")
        self.assertIn("compressed history", self.sent[-1]["messages"][1]["content"])
        self.assert_request(())
        self.agent.do_new("fresh")
        self.turn()
        self.assert_request(DEFAULT)

    def test_expansion_rejected_before_checkpoint(self):
        self.turn(choose())
        system, tools = self.agent.summary_middleware.request_inputs(self.agent._context_state())
        window = self.agent.context_budget.estimate(system, tools, []).total_tokens + 1800
        self.agent.close()
        self.agent = self.terminal(window)
        self.turn(choose("browser", "plan", "execution", "debug", "evidence", "schedule"))
        self.assertIn("上下文窗口不足", self.receipt("call_3")["error"])
        self.assertEqual(self.agent._context_state()["active_tool_groups"], [])
        self.assert_request(())


if __name__ == "__main__":
    unittest.main()
