"""Exercise work-plan checkpoints through the real agent with offline SSE replies."""
import json
import unittest

import httpx

import test_terminal_requests as support


UPDATE = "update_work_plan"
PLAN = {"summary": "目标甲", "items": [{"title": "独立步骤甲", "status": "in_progress"}]}
NEXT = {"summary": "目标乙", "items": [{"title": "独立步骤乙", "status": "completed"}]}


class WorkPlanProgress(unittest.TestCase):
    terminal = support.TerminalRequests.terminal

    def setUp(self):
        support.TerminalRequests.setUp(self)
        self.validate = ("validate_plan", {"plan_path": str(self.plan_path)})
        self.agent = self.terminal()
        self.events = []

    def send(self, request, **kwargs):
        reply = self.replies[0]
        if not isinstance(reply, list):
            return support.TerminalRequests.send(self, request, **kwargs)
        # Extend the fixture's first SSE delta with the rest of this tool batch.
        self.replies[0] = reply[0]
        response = support.TerminalRequests.send(self, request, **kwargs)
        first, rest = response.text.split("\n", 1)
        chunk = json.loads(first.removeprefix("data: "))
        calls = chunk["choices"][0]["delta"]["tool_calls"]
        for index, (name, args) in enumerate(reply[1:], 1):
            calls.append({"index": index, "type": "function", "id": f"extra_{index}",
                          "function": {"name": name, "arguments": json.dumps(args)}})
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                              content="data: " + json.dumps(chunk) + "\n" + rest)

    def turn(self, *calls):
        self.events.clear()
        self.replies = [*calls, "done"]
        start = len(self.sent)
        result = self.agent.ask_once("probe", event_sink=self.events.append)
        self.assertEqual(result["assistant_message"], "done")
        self.assertEqual(len(self.sent) - start, len(calls) + 1)

    def assert_plan(self, expected, *, updated=True):
        updates = [event.data for event in self.events if event.kind == "work_plan_updated"]
        self.assertEqual(updates, [expected] if updated else [])
        self.assertEqual(self.agent._work_plan_state(), expected)
        state = self.agent.client_status_snapshot()["context_state"]
        self.assertEqual(state["work_plan_items"], expected["items"])
        self.assertEqual(state.get("work_plan_summary", ""), expected["summary"])

    def system_text(self, index):
        return "\n".join(m["content"] for m in self.sent[index]["messages"] if m["role"] == "system")

    def tool_messages(self, *ids):
        messages = [m for m in self.sent[-1]["messages"] if m["role"] == "tool"]
        self.assertCountEqual([m["tool_call_id"] for m in messages], ids)
        return {m["tool_call_id"]: m["content"] for m in messages}

    def test_followup_and_restore(self):
        self.turn((UPDATE, PLAN), self.validate)
        self.assert_plan(PLAN)
        for index in (1, 2):
            self.assertIn("独立步骤甲", self.system_text(index))
            self.assertIn("目标甲", self.system_text(index))
        messages = self.tool_messages("call_1", "call_2")
        self.assertEqual(json.loads(messages["call_1"])["items"], PLAN["items"])
        self.assertTrue(json.loads(messages["call_2"])["ok"], messages["call_2"])
        self.agent = self.terminal()
        self.assertEqual(self.agent._work_plan_state(), PLAN)
        self.turn()
        self.assertIn("独立步骤甲", self.system_text(-1))
        self.assert_plan(PLAN, updated=False)

    def test_replace_and_clear(self):
        self.turn((UPDATE, PLAN))
        self.turn((UPDATE, NEXT))
        self.assert_plan(NEXT)
        self.assertNotIn("独立步骤甲", self.system_text(-1))
        self.assertIn("独立步骤乙", self.system_text(-1))
        self.turn((UPDATE, {"items": []}))
        self.assert_plan({"items": [], "summary": ""})
        self.assertNotIn("独立步骤乙", self.system_text(-1))
        self.assertNotIn("目标乙", self.system_text(-1))

    def test_schema_failure(self):
        self.turn((UPDATE, PLAN))
        self.turn((UPDATE, {"items": [{"title": "invalid", "status": "wrong_status"}]}))
        self.assert_plan(PLAN, updated=False)
        error = self.tool_messages("call_1", "call_3")["call_3"]
        self.assertIn("wrong_status", error)
        self.assertIn("in_progress", error)

    def test_business_failure(self):
        self.turn((UPDATE, PLAN))
        self.turn((UPDATE, {"items": PLAN["items"] * 2}))
        self.assert_plan(PLAN, updated=False)
        error = json.loads(self.tool_messages("call_1", "call_3")["call_3"])
        self.assertFalse(error["ok"])
        self.assertEqual(error["error"], "work plan 最多只能有一个 in_progress 步骤。")

        failed = [event.data for event in self.events if event.kind == "tool_finished"]
        self.assertEqual(len(failed), 1)
        self.assertFalse(failed[0]["ok"])
        self.assertEqual(failed[0]["phase"], "failed")
        self.assertEqual(failed[0]["result"]["error"], error["error"])
        self.assertTrue(any(e.kind == "activity" and e.data.get("phase") == "failed" for e in self.events))

    def test_reject_mixed_approval(self):
        protected = ("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True})
        self.replies = [[protected, (UPDATE, PLAN)], "done"]
        self.assertTrue(self.agent.ask_once("probe", event_sink=self.events.append)["pending_approval"])
        with self.agent.client_event_sink(self.events.append):
            self.agent.do_reject("skip-patch")
        self.assertEqual([e.text for e in self.events if e.kind == "error"], [])
        self.assertFalse(self.agent._current_interrupts())
        self.assertEqual(len(self.sent), 2)
        messages = self.tool_messages("call_1", "extra_1")
        self.assertIn("skip-patch", messages["call_1"])
        self.assertTrue(json.loads(messages["extra_1"])["ok"])
        self.assert_plan(PLAN)
        self.assertIn("独立步骤甲", self.system_text(-1))

    def test_conflicting_batch(self):
        self.turn((UPDATE, PLAN))
        self.turn([(UPDATE, NEXT), (UPDATE, {"items": []})])
        self.assert_plan(PLAN, updated=False)
        messages = self.tool_messages("call_1", "call_3", "extra_1")
        for call_id in ("call_3", "extra_1"):
            error = json.loads(messages[call_id])
            self.assertFalse(error["ok"])
            self.assertTrue(error["error"])

    def test_mixed_batch(self):
        self.turn([self.validate, (UPDATE, PLAN)])
        self.assert_plan(PLAN)
        self.assertIn("独立步骤甲", self.system_text(-1))
        for content in self.tool_messages("call_1", "extra_1").values():
            self.assertTrue(json.loads(content)["ok"], content)

    def test_interactive_stream(self):
        self.replies = [(UPDATE, PLAN), "done"]
        self.assertFalse(self.agent.run_event_turn("probe", self.events.append))
        self.assertEqual([e.text for e in self.events if e.kind == "error"], [])
        self.assertEqual(len(self.sent), 2)
        self.assert_plan(PLAN)
        self.assertIn("独立步骤甲", self.system_text(-1))
        self.assertEqual("".join(e.text for e in self.events if e.kind == "assistant_delta"), "done")


if __name__ == "__main__":
    unittest.main()
