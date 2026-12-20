"""Exercise ordinary tool correction through real LangGraph turns with offline SSE."""
import json
import unittest
from unittest.mock import patch

import test_work_plan_gate as gate
import test_work_plan_progress as progress
from test_acceptance_stream import change
from ai_automate_contro.ai.context_budget import ContextBudget
from ai_automate_contro.ai.verification import VerificationCancelled


BROKEN = '{"plan_path":"damaged-probe" "extra":1}'
BAD_SCHEMA = ("validate_plan", {})
BAD_PROGRESS = (progress.UPDATE, {"items": progress.PLAN["items"] * 2})


class ToolRepair(unittest.TestCase):
    fixture = gate.WorkPlanGate.fixture
    terminal = fixture.terminal
    turn = fixture.turn
    names = gate.WorkPlanGate.names

    def setUp(self):
        gate.WorkPlanGate.setUp(self)
        self.damage = {}

    def send(self, request, **kwargs):
        response = self.fixture.send(self, request, **kwargs)
        mutate = self.damage.get(len(self.sent))
        return change(response, mutate) if mutate else response

    @staticmethod
    def arguments(raw, index=0):
        def replace(frames):
            calls = frames[0]["choices"][0]["delta"]["tool_calls"]
            calls[index]["function"]["arguments"] = raw
        return replace

    def feedback(self, request, *ids):
        messages = self.sent[request]["messages"]
        replies = [m for m in messages if m["role"] == "tool"]
        self.assertCountEqual([m["tool_call_id"] for m in replies], ids)
        requests = [c["id"] for m in messages for c in m.get("tool_calls", [])]
        self.assertCountEqual(requests, ids)
        return [json.loads(m["content"]) for m in replies]

    def test_bad_json_reasks_without_checkpointing_or_executing_batch(self):
        self.damage[1] = self.arguments(BROKEN, 1)
        self.turn([self.read, self.validate], self.validate)
        self.assertEqual(self.names(), ["validate_plan"])
        errors = self.feedback(1, "call_1", "extra_1")
        self.assertIn(BROKEN, str(errors))
        self.assertTrue(all(not e["executed"] and e["retryable"] for e in errors))
        self.assertTrue(self.feedback(2, "call_2")[0]["ok"])
        self.assertNotIn("damaged-probe", str(self.terminal()._current_messages()))

    def test_non_object_interactive_repair(self):
        self.damage[1] = self.arguments('[1,2]')
        self.replies = [self.validate, self.validate, "done"]
        self.assertFalse(self.agent.run_event_turn("probe", self.events.append))
        self.assertEqual(self.names(), ["validate_plan"])
        self.assertFalse(self.feedback(1, "call_1")[0]["executed"])
        self.assertEqual("".join(e.text for e in self.events if e.kind == "assistant_delta"), "done")

    def test_schema_and_unknown_errors_reject_entire_batch(self):
        self.turn([self.read, BAD_SCHEMA, ("missing_tool", {})], self.validate)
        self.assertEqual(self.names(), ["validate_plan"])
        errors = self.feedback(1, "call_1", "extra_1", "extra_2")
        for error in errors:
            self.assertFalse(error["ok"])
            self.assertFalse(error["executed"])
            self.assertTrue(error["retryable"])
        self.assertIn("plan_path", str(errors))
        self.assertIn("missing_tool", str(errors))

    def test_repaired_patch_still_needs_approval(self):
        self.replies = [(gate.PATCH[0], {}), gate.PATCH, "done"]
        self.assertTrue(self.agent.ask_once("probe")["pending_approval"])
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.feedback(1, "call_1")[0]["executed"])
        self.agent.do_reject("do-not-apply")
        self.assertIn("do-not-apply", self.sent[-1]["messages"][-1]["content"])
        self.assertEqual(self.names(), [])
        self.assertEqual(len(self.sent), 3)

    def test_mixed_errors_share_limit(self):
        self.damage[1] = self.arguments(BROKEN)
        self.replies = [self.validate, BAD_SCHEMA, BAD_PROGRESS, "must not send"]
        with self.assertRaisesRegex(ValueError, "纠正") as raised:
            self.agent.ask_once("probe")
        self.assertIn("in_progress", str(raised.exception))
        self.assertEqual(self.replies, ["must not send"])
        self.assertFalse(self.agent._work_plan_state()["items"])
        self.assertNotIn("validate_plan", self.names())

    def test_success_resets_consecutive_limit(self):
        self.damage = {1: self.arguments(BROKEN), 4: self.arguments(BROKEN)}
        self.turn(self.validate, BAD_SCHEMA, gate.START, self.validate, BAD_SCHEMA, self.validate)
        self.assertEqual(self.names(), [progress.UPDATE, "validate_plan"])

    def test_repair_budget_is_checked_before_resend(self):
        original = self.agent.context_budget

        def estimate(*args, **kwargs):
            budget = ContextBudget(5000) if self.sent else original
            return budget.estimate(*args, **kwargs)

        self.damage[1] = self.arguments(BROKEN)
        self.replies = [self.validate, "must not send"]
        with patch.object(self.agent, "context_budget") as budget:
            budget.estimate.side_effect = estimate
            with self.assertRaisesRegex(ValueError, "上下文窗口不足"):
                self.agent.ask_once("probe")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.names(), [])

    def test_cancel_before_repair(self):
        def cancel(frames):
            self.arguments(BROKEN)(frames)
            self.agent._cancel_agent_turn()

        self.damage[1] = cancel
        self.replies = [self.validate, "must not send"]
        with self.assertRaises(VerificationCancelled):
            self.agent.ask_once("probe")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.names(), [])

    def test_untrusted_frames_are_not_repaired(self):
        def truncate(frames):
            self.arguments(BROKEN)(frames)
            frames.pop(1)

        for mutate in (truncate, self.arguments('{"plan_path":"x","plan_path":"y"}')):
            with self.subTest(mutate=mutate):
                self.damage[len(self.sent) + 1] = mutate
                self.replies = [self.validate, "must not send"]
                with self.assertRaises(ValueError):
                    self.agent.ask_once("probe")
                self.assertEqual(self.replies, ["must not send"])
                self.assertEqual(self.names(), [])


if __name__ == "__main__":
    unittest.main()
