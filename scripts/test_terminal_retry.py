"""Exercise the SDK retry loop without sending network requests."""
import json
import unittest
from unittest.mock import patch

import httpx
from openai import APIConnectionError

import test_acceptance_guard as guard
import test_context_budget as budget
from test_terminal_requests import REVIEW_AND_RUN
from ai_automate_contro.ai import plan_tools
from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.ai.verification import VerificationCancelled


class TerminalRetry(unittest.TestCase):
    def setUp(self):
        guard.AcceptanceGuard.setUp(self)
        config = self.root / "plans/config.json"
        data = json.loads(config.read_text("utf8"))
        data["ai_services"]["default"].update(context_window_tokens=32000, max_output_tokens=2048)
        config.write_text(json.dumps(data), encoding="utf8")
        self.agent = guard.AcceptanceGuard.terminal(self)
        self.client = self.agent.model.root_client
        self.execute = self.enterContext(patch.object(plan_tools, "execute_plan", wraps=plan_tools.execute_plan))
        self.attempts = []

    def send(self, request, **kwargs):
        self.attempts.append(request.content)
        if self.replies[0] == "connect":
            self.replies.pop(0)
            raise httpx.ConnectError("offline connection failed", request=request)
        return guard.AcceptanceGuard.send(self, request, **kwargs)

    def cancel_during_backoff(self, *, draft=False):
        def cancel(*args, **kwargs):
            stopped = self.agent.cancel_verification() if draft else self.agent._cancel_agent_turn()
            self.assertTrue(stopped)

        return self.enterContext(patch.object(self.client, "_sleep_for_retry", side_effect=cancel))

    def test_connection_recovers_after_execution(self):
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "connect", "done"]
        self.assertEqual(self.agent.ask_once(guard.TASK)["assistant_message"], "done")
        self.assertEqual(len(self.attempts), 5)
        self.assertEqual(self.attempts[-2], self.attempts[-1])
        self.execute.assert_called_once()
        directory = self.execute.call_args.kwargs["output_dir"]
        record = RunJournal(self.root).get(directory.name.split("-")[-1])
        self.assertEqual(record["status"], "completed")

    def test_connection_exhausted_after_execution(self):
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "connect", "connect"]
        events = []
        with self.assertRaises(APIConnectionError) as caught:
            self.agent.ask_once(guard.TASK, event_sink=events.append)
        self.assertIsInstance(caught.exception.__cause__, httpx.ConnectError)
        self.assertEqual(len(self.attempts), 5)
        self.assertEqual(self.attempts[-2], self.attempts[-1])
        self.assert_pending(events)

    def assert_pending(self, events):
        self.execute.assert_called_once()
        row, = RunJournal(self.root).pending()
        self.assertEqual(row["status"], "unknown")
        error, = [e for e in events if e.kind == "error"]
        self.assertIn("ai recovery show " + row["run_id"], error.text)

    def test_retry_disabled(self):
        self.replies = ["connect", "unexpected"]
        with patch.object(self.client, "max_retries", 0), self.assertRaises(APIConnectionError):
            self.agent.ask_once(guard.TASK)
        self.assertEqual(len(self.attempts), 1)
        self.execute.assert_not_called()

    def test_cancel_after_execution(self):
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "connect", "unexpected"]
        events = []
        backoff = self.cancel_during_backoff()
        with self.assertRaisesRegex(VerificationCancelled, "本轮请求已取消"):
            self.agent.ask_once(guard.TASK, event_sink=events.append)
        backoff.assert_called_once()
        self.assertEqual(len(self.attempts), 4)
        self.assert_pending(events)
        self.replies = ["new turn"]
        self.assertEqual(self.agent.ask_once("next")["assistant_message"], "new turn")
        self.execute.assert_called_once()

    def test_cancel_acceptance_retry(self):
        self.replies = [503, self.review, "unexpected"]
        self.cancel_during_backoff()
        with self.assertRaises(VerificationCancelled):
            self.agent.ask_once(guard.TASK, acceptance_file=self.path)
        self.assertEqual(len(self.attempts), 1)
        self.execute.assert_not_called()

    def test_cancel_draft_retry(self):
        self.replies = [503, "unexpected"]
        self.cancel_during_backoff(draft=True)
        events = []
        self.agent.run_event_turn(f"/verify {self.plan_path} | {guard.TASK}", events.append)
        self.assertEqual(len(self.attempts), 1)
        self.assertTrue(any("已取消起草" in e.text for e in events))
        self.assertIsNone(self.agent._proposal)

    def test_cancel_summary_retry(self):
        history = budget.ContextBudgetIntegration.seed(self, self.agent)
        self.replies = [503, "unexpected summary", "unexpected answer"]
        self.cancel_during_backoff()
        with self.assertRaises(VerificationCancelled):
            self.agent.ask_once("continue")
        self.assertEqual(len(self.attempts), 1)
        self.assertNotIn("tools", json.loads(self.attempts[0]))
        self.assertEqual(self.agent._current_messages()[:-1], history)
        self.assertEqual(budget.ContextBudgetIntegration.archives(self), [])


if __name__ == "__main__":
    unittest.main()
