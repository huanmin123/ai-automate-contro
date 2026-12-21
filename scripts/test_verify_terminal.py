"""Interactive verification through terminal events, offline SSE and local Chromium."""
import asyncio
import json
from threading import Event
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import test_acceptance_browser as browser
import test_acceptance_guard as guard
import test_acceptance_stream as stream
import test_work_plan_progress as batches
from ai_automate_contro.ai.image_attachments import ImageAttachment
from ai_automate_contro.client.backend import AITerminalBackend


class VerifyTerminal(unittest.TestCase):
    prepare = browser.AcceptanceBrowser.prepare

    def setUp(self):
        browser.AcceptanceBrowser.setUp(self)
        self.request = f"/verify {self.plan_path} | {browser.TASK}"
        self.draft = json.dumps({k: v for k, v in self.spec.items() if k != "plan_path"})
        self.truncate = self.cancel_on_run = False

    def send(self, request, **kwargs):
        reply = self.replies[0]
        response = batches.WorkPlanProgress.send(self, request, **kwargs)
        if self.cancel_on_run and isinstance(reply, tuple) and reply[0] == "run_plan":
            self.cancelled = self.agent.cancel_verification()
        if self.truncate:
            return stream.change(response, lambda frames: frames.pop(1))
        return response

    def turn(self, line, on_wait=None):
        events = []

        def sink(event):
            events.append(event)
            if event.kind == "approval_requested":
                try:
                    if on_wait:
                        on_wait()
                finally:
                    wait = self.agent._current_ai_confirmation()
                    if wait is not None and not wait.event.is_set():
                        self.agent.cancel_verification()

        self.agent.run_event_turn(line, sink)
        return events

    def proposal(self):
        self.prepare()
        self.replies.insert(0, self.draft)
        start = len(self.sent)
        events = self.turn(self.request)
        self.assertEqual(len(self.sent), start + 1)
        previews = [e.text for e in events if e.kind == "system_output" and e.data.get("verification") == "proposal"]
        self.assertEqual(len(previews), 1, [e.text for e in events])
        self.assertIn("#total", previews[0])
        command, = re.findall(r"^/verify confirm [0-9a-f]{12}$", previews[0], re.M)
        return command

    def rejected(self, line):
        before = len(self.sent)
        events = self.turn(line)
        self.assertTrue(any(e.kind == "error" for e in events), [e.text for e in events])
        self.assertEqual(len(self.sent), before)

    def confirm(self, command, verdict, on_wait=None):
        start = len(self.sent)
        events = self.turn(command, on_wait)
        results = [e for e in events if e.kind == "system_output" and e.data.get("verification") == "result"]
        self.assertEqual(len(results), 1, [e.text for e in events])
        summary = results[0].data["acceptance"]
        self.assertEqual(summary["scope"], "turn")
        self.assertEqual(summary["verdict"], verdict, summary)
        self.assertIn(verdict, results[0].text)
        self.assertNotIn("验收通过", "".join(e.text for e in events))
        for body in self.sent[start:]:
            self.assertEqual({t["function"]["name"] for t in body["tools"]}, browser.TOOLS)
        return summary

    def test_draft_and_single_run(self):
        self.html = '<div id="total">99</div>'
        command = self.proposal()
        body, = self.sent
        self.assertFalse(body.get("tools"))
        system, user = body["messages"]
        self.assertEqual(system["role"], "system")
        self.assertEqual(json.loads(user["content"]), dict(task=browser.TASK, steps=[
            dict(action="open_browser", name="test"), self.plan["steps"][1],
        ]))
        self.assertFalse((self.plan_path.parent / "output").exists())
        proposal_turn_id = self.agent._proposal.acceptance.identity["turn_id"]
        summary = self.confirm(command, "product_defect")
        self.assertFalse(self.replies)
        report = json.loads(Path(summary["report_path"]).read_bytes())
        self.assertEqual(report["conditions"], self.spec)
        self.assertEqual(report["observed"]["checks"][0]["text"], "99")
        self.assertEqual(summary["proposal_turn_id"], proposal_turn_id)
        self.assertNotEqual(summary["turn_id"], summary["proposal_turn_id"])
        self.rejected(command)

    def test_invalid_drafts(self):
        self.prepare()
        for reply in [json.dumps(self.spec), '{"missing":"请说明金额"}', self.draft[:-1], guard.APPROVE]:
            with self.subTest(reply=reply):
                self.replies = [reply]
                events = self.turn(self.request)
                self.assertTrue(any(e.kind == "error" for e in events))
                self.assertFalse(any(e.data.get("verification") for e in events))
                self.assertFalse(self.agent._current_interrupts())
        self.truncate = True
        self.replies = [self.draft]
        self.assertTrue(any(e.kind == "error" for e in self.turn(self.request)))
        self.assertEqual(len(self.sent), 5)

    def test_next_raw_line_only(self):
        for suffix in ["\n", " ", "x"]:
            with self.subTest(suffix=suffix):
                command = self.proposal()
                self.rejected(command + suffix)
                self.rejected(command)
        for line in ["/status", "/verify cancel"]:
            command = self.proposal()
            self.turn(line)
            self.rejected(command)

    def test_unconfirmed_reply_is_not_forwarded(self):
        command = self.proposal()
        self.replies = ["普通回复"]
        events = self.turn("继续")
        self.assertIn("请重新发送", "".join(e.text for e in events))
        self.assertEqual(len(self.sent), 1)
        self.rejected(command)
        self.turn("普通问题")
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.replies)

    def test_new_proposal_replaces_old(self):
        first = self.proposal()
        self.draft = self.draft.replace("100", "111")
        second = self.proposal()
        self.assertNotEqual(first, second)
        self.rejected(first)
        self.rejected(second)

    def test_signature_and_thread(self):
        command = self.proposal()
        self.plan["name"] = "changed"
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        self.rejected(command)
        command = self.proposal()
        with patch.object(self.agent, "thread_id", "other"):
            self.rejected(command)
        self.rejected(command)

    def test_busy_attachment_and_approval(self):
        self.prepare()
        turn = self.agent._begin_agent_turn("busy")
        try:
            self.rejected(self.request)
        finally:
            self.agent._finish_agent_turn(turn)
        path = self.root / "pending.png"
        attachment = ImageAttachment(str(path), path, path.name, "image/png", 1)
        with patch.object(self.agent, "_pending_attachments", [attachment]):
            self.rejected(self.request)
        self.replies = [guard.APPROVE]
        self.turn("test")
        self.assertTrue(self.agent._current_interrupts())
        self.rejected(self.request)

    def test_mixed_batch(self):
        command = self.proposal()
        self.replies = [[guard.APPROVE, self.replies[-2]]]
        self.confirm(command, "blocked")
        self.assertFalse(self.agent._current_interrupts())
        self.assertFalse(list(self.plan_path.parent.glob("output/*/state.json")))

    def test_cancel_before_dispatch(self):
        command = self.proposal()
        self.cancel_on_run = True
        self.confirm(command, "blocked")
        self.assertTrue(self.cancelled)
        self.assertFalse(list(self.plan_path.parent.glob("output/*/state.json")))
        self.assertFalse(self.agent.cancel_verification())

    def test_continue(self):
        self.plan["steps"].insert(0, dict(action="manual_confirm", prompt="请确认"))
        decisions = []

        def answer():
            for text in ["我大概已经操作好了", "继续"]:
                decisions.append(self.agent.submit_ai_confirmation_reply(text))

        self.confirm(self.proposal(), "passed", answer)
        self.assertEqual(decisions, [False, True])
        self.assertFalse(self.replies)

    def test_stop(self):
        self.plan["steps"].insert(0, dict(action="manual_confirm", prompt="请确认"))
        answers = []
        self.confirm(self.proposal(), "blocked", lambda: answers.append(self.agent.submit_ai_confirmation_reply("停止")))
        self.assertEqual(answers, [True])

    def test_close_during_draft_budget_preflight(self):
        self.prepare()
        self.replies = [self.draft]
        budget = self.agent.context_budget
        original = type(budget).estimate

        def close_before_model(instance, *args, **kwargs):
            estimate = original(instance, *args, **kwargs)
            self.agent.close()
            return estimate

        with patch.object(type(budget), "estimate", close_before_model):
            events = self.turn(self.request)
        self.assertEqual(len(self.sent), 0)
        self.assertFalse(any(e.data.get("verification") == "proposal" for e in events))
        self.assertIsNone(self.agent._proposal)
        self.assertIsNone(self.agent._checkpoint_connection)

    def test_direct_close_defers_checkpoint(self):
        self.plan["steps"].insert(0, dict(action="manual_confirm", prompt="请确认"))
        seen = []

        def close():
            self.agent.close()
            seen.append(self.agent._checkpoint_connection is not None)

        self.confirm(self.proposal(), "blocked", close)
        self.assertEqual(seen, [True])
        self.assertIsNone(self.agent._checkpoint_connection)
        self.assertEqual(self.replies, ["验收通过"])

    def test_close_before_dispatch_and_cancel_close_waiter(self):
        backend = AITerminalBackend(self.root)
        backend._terminal = self.agent
        ready, release = Event(), Event()
        command = self.proposal()

        def delayed_terminal():
            ready.set()
            if not release.wait(10):
                raise TimeoutError("worker not released")
            return self.agent

        async def scenario():
            stream = backend.stream(command)
            await anext(stream)
            self.assertTrue(await asyncio.to_thread(ready.wait, 5))
            waiter = asyncio.create_task(backend.close())
            try:
                await asyncio.sleep(0)
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                self.assertIsNotNone(self.agent._checkpoint_connection)
            finally:
                release.set()
            await asyncio.wait_for(backend.close(), 10)
            await stream.aclose()
            self.assertEqual([item async for item in backend.stream(command)], [])

        with patch.object(backend, "_require_terminal", side_effect=delayed_terminal):
            asyncio.run(scenario())
        self.assertIsNone(self.agent._checkpoint_connection)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse((self.plan_path.parent / "output").exists())

    def test_cancel_caught_by_trigger(self):
        self.plan["steps"].insert(0, dict(
            action="trigger", type="interval", every_seconds=1, run_immediately=True,
            max_runs=1, on_error="stop_trigger", steps=[dict(action="manual_confirm", prompt="请确认")],
        ))
        answers = []
        command = self.proposal()
        middleware = self.agent.summary_middleware
        def cancel():
            answers.append(self.agent.cancel_verification())
            # A cancelled round must skip even the pre-model window check.
            self.never = self.enterContext(patch.object(middleware, "compress_messages",
                                                        side_effect=ValueError("over budget")))

        self.confirm(command, "blocked", cancel)
        self.never.assert_not_called()
        self.assertEqual(answers, [True])
        self.assertEqual(self.replies, ["验收通过"])
        result, = self.plan_path.parent.glob("output/*/result.json")
        self.assertEqual(json.loads(result.read_bytes())["status"], "stopped")
        events = result.with_name("events.jsonl").read_text(encoding="utf8")
        self.assertNotIn("open_browser", events)
        self.assertNotIn("navigate", events)


if __name__ == "__main__":
    unittest.main()
