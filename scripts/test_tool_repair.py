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

    @staticmethod
    def length(frames):
        frames[1]["choices"][0]["finish_reason"] = "length"

    @staticmethod
    def reuse(identifier):
        def change_id(frames):
            frames[0]["choices"][0]["delta"]["tool_calls"][0]["id"] = identifier
        return change_id

    def test_length_replaces_progress_only_once_and_restores_tools(self):
        def truncate(frames):
            self.arguments('{"items":[{"title":"discard-progress"}]}')(frames)
            self.length(frames)

        self.damage[2] = truncate
        self.turn(self.validate, gate.START, gate.START, self.read)
        self.assertEqual(self.names(), ["validate_plan", progress.UPDATE, "read_plan_package"])
        before, repair, restored = self.sent[1:4]
        self.assertIn("当前入口参数示例", before["messages"][0]["content"])
        self.assertNotIn("当前入口参数示例", repair["messages"][0]["content"])
        self.assertEqual([t["function"]["name"] for t in repair["tools"]], [progress.UPDATE])
        self.assertEqual(repair["messages"][1:], before["messages"][1:])
        self.assertIn("不要续写", repair["messages"][0]["content"])
        self.assertNotIn("不要续写", restored["messages"][0]["content"])
        self.assertGreater(len(restored["tools"]), 1)
        self.assertEqual(restored["messages"][-1]["tool_call_id"], "call_3")
        self.assertNotIn("discard-progress", str(self.sent))
        self.assertNotIn("call_2", str(self.agent.graph.get_state(self.agent._graph_config()).values["messages"]))
        event, = [e for e in self.events if e.data.get("source_kind") == "tool_argument_repair"]
        self.assertIn("length", event.data["error"])
        self.assertIn("discard-progress", event.data["raw_calls"][0]["arguments"])

    def test_partial_progress_event_turn(self):
        def truncate(frames):
            self.arguments('{"items":[')(frames)
            self.length(frames)

        self.damage[1] = truncate
        self.replies = [gate.START, gate.START, "done"]
        self.agent.run_event_turn("probe", self.events.append)
        self.assertEqual(self.names(), [progress.UPDATE])
        self.assertEqual(sum(e.kind == "work_plan_updated" for e in self.events), 1)
        self.assertFalse(self.replies)

    def test_untrusted_length_is_terminal(self):
        for call, mutate in [
            (self.validate, None), ([gate.START, self.read], None),
            (gate.START, lambda delta: delta.update(content="unfinished")),
            (gate.START, lambda delta: delta["tool_calls"][0].update(id=" ")),
            (gate.START, lambda delta: delta["tool_calls"][0].update(index=1)),
            (gate.START, lambda delta: delta["tool_calls"][0]["function"].update(arguments="")),
        ]:
            def damage(frames):
                self.length(frames)
                if mutate:
                    mutate(frames[0]["choices"][0]["delta"])
            with self.subTest(call=call, mutate=mutate):
                self.damage[len(self.sent) + 1] = damage
                self.replies = [call, "must not send"]
                with self.assertRaisesRegex(ValueError, "模型响应不完整"):
                    self.agent.ask_once("probe")
                self.assertEqual(self.replies, ["must not send"])
                self.assertEqual(self.names(), [])

    def test_regeneration_never_dispatches_a_substitute(self):
        def mixed(frames):
            frames[0]["choices"][0]["delta"]["content"] = "unexpected text"

        for reply, mutate in [
            (gate.PATCH, None), (self.validate, None), ("done", None),
            ([gate.START, self.validate], None), (gate.START, mixed),
            (gate.START, self.length), (gate.START, self.arguments(BROKEN)),
            ((progress.UPDATE, {}), None), (gate.START, "same"),
        ]:
            with self.subTest(reply=reply, mutate=mutate):
                first = len(self.sent) + 1
                self.damage[first] = self.length
                if mutate:
                    self.damage[first + 1] = self.reuse(f"call_{first}") if mutate == "same" else mutate
                self.replies = [gate.START, reply, "must not send"]
                with self.assertRaises(ValueError):
                    self.agent.ask_once("probe")
                self.assertEqual(self.replies, ["must not send"])
                self.assertEqual(self.names(), [])
                messages = self.agent.graph.get_state(self.agent._graph_config()).values["messages"]
                self.assertFalse(any(getattr(m, "tool_calls", []) for m in messages))
                self.assertNotIn("unexpected text", str(messages))

    def test_regeneration_rejects_previous_dispatch_id(self):
        self.damage = {2: self.length, 3: self.reuse("call_1")}
        self.replies = [self.validate, gate.START, gate.START]
        with self.assertRaisesRegex(ValueError, "新 ID"):
            self.agent.ask_once("probe")
        self.assertEqual(self.names(), ["validate_plan"])

    def test_regeneration_rejects_temporary_id(self):
        self.damage = {1: self.arguments(BROKEN), 2: self.length, 3: self.reuse("call_1")}
        self.replies = [self.validate, gate.START, gate.START]
        with self.assertRaisesRegex(ValueError, "新 ID"):
            self.agent.ask_once("probe")
        self.assertEqual(self.names(), [])

    def test_length_cap_survives_success_and_resets_next_turn(self):
        self.damage = {1: self.length, 3: self.length, 4: self.length}
        self.replies = [gate.START, gate.START, gate.START, "must not send"]
        with self.assertRaisesRegex(ValueError, "模型响应不完整"):
            self.agent.ask_once("probe")
        self.assertEqual(self.replies, ["must not send"])
        self.assertEqual(self.names(), [progress.UPDATE])
        self.turn(gate.START, gate.START)
        self.assertEqual(self.names(), [progress.UPDATE, progress.UPDATE])

    def test_regeneration_shares_progress_error_limit(self):
        self.damage = {1: self.arguments(BROKEN), 2: self.length}
        self.replies = [self.validate, gate.START, BAD_PROGRESS, "must not send"]
        with self.assertRaisesRegex(ValueError, "纠正") as caught:
            self.agent.ask_once("probe")
        self.assertIn("in_progress", str(caught.exception))
        self.assertEqual(self.replies, ["must not send"])
        self.assertFalse(self.agent._work_plan_state()["items"])

    def test_approval_resume_never_regenerates(self):
        self.replies = [gate.PATCH, gate.START, "must not send"]
        self.damage[2] = self.length
        self.assertTrue(self.agent.ask_once("probe")["pending_approval"])
        with patch.object(self.agent, "_emit_error") as errors:
            self.agent.do_reject("do not apply")
        self.assertIn("模型响应不完整", str(errors.call_args.args[0]))
        self.assertEqual(self.replies, ["must not send"])
        self.assertEqual(self.names(), [])

    def test_regeneration_rechecks_context_and_cancel(self):
        original = self.agent.context_budget

        def estimate(*args, **kwargs):
            budget = ContextBudget(5000) if self.sent else original
            return budget.estimate(*args, **kwargs)

        self.damage[1] = self.length
        self.replies = [gate.START, "must not send"]
        with patch.object(self.agent, "context_budget") as budget:
            budget.estimate.side_effect = estimate
            with self.assertRaisesRegex(ValueError, "上下文窗口不足"):
                self.agent.ask_once("probe")
        self.assertEqual(len(self.sent), 1)

        def cancel(frames):
            self.length(frames)
            self.agent._cancel_agent_turn()
        self.damage[2] = cancel
        self.replies = [gate.START, "must not send"]
        with self.assertRaises(VerificationCancelled):
            self.agent.ask_once("probe")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.names(), [])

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
