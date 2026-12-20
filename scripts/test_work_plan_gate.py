"""Verify pre-dispatch checks using the normal agent with offline SSE replies."""
import json
import unittest
from unittest.mock import patch

import httpx

import test_work_plan_progress as support
from ai_automate_contro.ai import langgraph_tools


START = (support.UPDATE, dict(support.PLAN, goal={"objective": "复核", "acceptance": ["校验成功"]}))
PATCH = ("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True})


class WorkPlanGate(unittest.TestCase):
    fixture = support.WorkPlanProgress
    send = fixture.send
    turn = fixture.turn
    terminal = fixture.terminal
    tool_messages = fixture.tool_messages

    def setUp(self):
        self.fixture.setUp(self)
        self.read = ("read_plan_package", {"plan_path": str(self.plan_path)})
        self.dispatch = self.enterContext(patch.object(
            langgraph_tools, "call_ai_terminal_tool", wraps=langgraph_tools.call_ai_terminal_tool,
        ))

    def names(self):
        return [call.args[0] for call in self.dispatch.call_args_list]

    def test_single_query_and_session_calls(self):
        self.turn(("select_tool_groups", {"groups": ["plan"]}), self.read)
        self.turn(self.validate)
        self.assertEqual(self.names(), ["select_tool_groups", "read_plan_package", "validate_plan"])

    def test_parallel_refusal_preserves_pairing(self):
        self.turn([self.read, self.validate])
        self.assertEqual(self.names(), [])
        for content in self.tool_messages("call_1", "extra_1").values():
            result = json.loads(content)
            self.assertFalse(result["ok"])
            self.assertIn("update_work_plan", result["error"])
        self.assertFalse(self.agent._work_plan_state()["items"])

    def test_serial_only_retry_missing_operation(self):
        self.turn(self.read, self.validate, START, self.validate)
        self.assertEqual(self.names(), ["read_plan_package", support.UPDATE, "validate_plan"])
        messages = self.tool_messages("call_1", "call_2", "call_3", "call_4")
        self.assertEqual([json.loads(messages[f"call_{i}"])["ok"] for i in range(1, 5)],
                         [True, False, True, True])

    def test_same_batch_keeps_plan_but_cannot_use_it_yet(self):
        self.turn([self.read, START, self.validate], self.read)
        self.assertEqual(self.names(), [support.UPDATE, "read_plan_package"])
        messages = self.tool_messages("call_1", "extra_1", "extra_2", "call_2")
        self.assertTrue(json.loads(messages["extra_1"])["ok"])
        self.assertFalse(json.loads(messages["call_1"])["ok"])
        self.assertFalse(json.loads(messages["extra_2"])["ok"])
        self.assertTrue(json.loads(messages["call_2"])["ok"])

    def test_old_goal_requires_current_turn_update(self):
        self.turn(START)
        self.turn([self.read, self.validate], (support.UPDATE, support.PLAN), [self.read, self.validate])
        self.assertEqual(self.names()[:2], [support.UPDATE, support.UPDATE])
        self.assertCountEqual(self.names()[2:], ["read_plan_package", "validate_plan"])

    def test_no_goal_or_blocked_goal_does_not_open_gate(self):
        self.turn((support.UPDATE, support.PLAN), [self.read, self.validate])
        self.turn((support.UPDATE, dict(START[1], progress={"status": "blocked", "blocker": "缺数据"})),
                  [self.read, self.validate])
        self.assertEqual(self.agent._work_plan_state()["goal"]["status"], "blocked")
        self.assertEqual(self.names(), [support.UPDATE, support.UPDATE])

    def test_protected_batch_stops_before_approval(self):
        self.replies = [[self.read, PATCH]]
        with self.assertRaisesRegex(ValueError, "审批前停止"):
            self.agent.ask_once("probe")
        self.assertFalse(self.agent._current_interrupts())
        self.assertEqual(self.names(), [])

    def test_duplicate_ids_stop_before_dispatch(self):
        def duplicate(request, **kwargs):
            response = self.send(request, **kwargs)
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  content=response.content.replace(b"extra_1", b"call_1"))

        self.replies = [[START, self.read]]
        with patch.object(httpx.Client, "send", side_effect=duplicate), self.assertRaisesRegex(ValueError, "ID 重复"):
            self.agent.ask_once("probe")
        self.assertEqual(self.names(), [])


if __name__ == "__main__":
    unittest.main()
