"""Exercise ordinary turn settlement through the real offline agent and executor."""
import json
import unittest
from unittest.mock import patch

import httpx
import test_acceptance_guard as guard
from test_acceptance_stream import change
from test_terminal_requests import REVIEW_AND_RUN
from ai_automate_contro.ai import plan_tools, terminal
from ai_automate_contro.ai.context_budget import ContextBudget
from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.ai.terminal import AITerminal


class TurnRecovery(unittest.TestCase):
    def setUp(self):
        guard.AcceptanceGuard.setUp(self)
        self.agent = guard.AcceptanceGuard.terminal(self)
        self.execute = self.enterContext(patch.object(plan_tools, "execute_plan", wraps=plan_tools.execute_plan))
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call]
        self.truncate = False

    def send(self, request, **kwargs):
        response = guard.AcceptanceGuard.send(self, request, **kwargs)
        if callable(self.truncate) and self.execute.called:
            mutate, self.truncate = self.truncate, False
            return change(response, mutate)
        if self.truncate and self.execute.called:
            self.truncate = False
            return change(response, lambda frames: frames.pop(1))
        return response

    def unknown(self):
        self.assertEqual(self.execute.call_count, 1)
        pending, = RunJournal(self.root).pending()
        self.assertEqual(pending["status"], "unknown")
        return pending

    def blocked(self):
        self.assertEqual(self.execute.call_count, 1)
        tool = self.sent[-1]["messages"][-1]
        self.assertEqual(tool["role"], "tool")
        result = json.loads(tool["content"])
        self.assertFalse(result["ok"])
        self.assertIn("ai recovery", result["error"])

    def test_success(self):
        self.replies.append("done")
        self.agent.ask_once(guard.TASK)
        self.execute.assert_called_once()
        directory = self.execute.call_args.kwargs["output_dir"]
        record = RunJournal(self.root).get(directory.name.split("-")[-1])
        self.assertEqual(record["status"], "completed")

    def test_same_source_different_call(self):
        self.replies.extend([self.run_call, "done"])
        self.agent.ask_once(guard.TASK)
        self.blocked()

    def test_disconnect_reopen_and_reconcile(self):
        self.replies.append("disconnect")
        with self.assertRaisesRegex(httpx.ReadError, "offline stream interrupted"):
            self.agent.ask_once(guard.TASK)
        pending = self.unknown()
        self.plan["steps"][0]["message"] = "changed"
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        other = AITerminal(self.root, thread_id="reopened")
        self.addCleanup(other.close)
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "blocked"]
        other.ask_once(guard.TASK)
        self.blocked()
        RunJournal(self.root).reconcile(pending["run_id"], "no_effect", "offline print only")
        self.assertEqual(self.execute.call_count, 1)
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "done"]
        other.ask_once(guard.TASK)
        self.assertEqual(self.execute.call_count, 2)
        self.assertEqual(RunJournal(self.root).pending(), [])

    def test_budget_rejected_after_run(self):
        original = self.agent.context_budget

        def estimate(*args, **kwargs):
            budget = ContextBudget(5000) if self.execute.called else original
            return budget.estimate(*args, **kwargs)

        with patch.object(self.agent, "context_budget") as budget:
            budget.estimate.side_effect = estimate
            with self.assertRaisesRegex(ValueError, "上下文窗口不足"):
                self.agent.ask_once(guard.TASK)
        self.unknown()
        self.assertEqual(len(self.sent), 3)

    def test_truncated_arguments_with_finish_frame(self):
        def damage(frames):
            function = frames[0]["choices"][0]["delta"]["tool_calls"][0]["function"]
            function["arguments"] = function["arguments"][:-1] + ', "variable_overrides":'

        self.truncate = damage
        self.replies.extend([self.run_call, "unexpected"])
        with self.assertRaisesRegex(ValueError, "ai recovery"):
            self.agent.ask_once(guard.TASK)
        self.assertEqual(self.replies, ["unexpected"])
        self.unknown()

    def test_split_multiple_calls(self):
        def split(frames):
            batch = frames[0]["choices"][0]["delta"]["tool_calls"]
            rest = []
            for index, call in enumerate(batch):
                function = call["function"]
                rest.append(dict(index=index, function=dict(arguments=function["arguments"][2:])))
                function["arguments"] = function["arguments"][:2]
            frames.insert(1, dict(frames[0], choices=[dict(index=0, delta=dict(tool_calls=rest), finish_reason=None)]))

        self.truncate = split
        self.replies.extend([[("validate_plan", self.run_call[1]), ("read_plan_package", self.run_call[1])], "done"])
        self.assertEqual(self.agent.ask_once(guard.TASK)["assistant_message"], "done")
        self.assertEqual(len([m for m in self.sent[-1]["messages"][-2:] if m["role"] == "tool"]), 2)
        self.assertFalse(RunJournal(self.root).pending())

    def test_truncated_answer(self):
        self.truncate = True
        self.replies.append("unfinished")
        with self.assertRaisesRegex(ValueError, "ai recovery"):
            self.agent.ask_once(guard.TASK)
        self.unknown()

    def test_truncated_tool_before_normal_answer(self):
        self.truncate = True
        self.replies.extend([self.run_call, "done"])
        with patch.object(terminal, "plan_call", wraps=terminal.plan_call) as dispatch:
            with self.assertRaisesRegex(ValueError, "ai recovery"):
                self.agent.ask_once(guard.TASK)
            dispatch.assert_called_once()
        self.assertEqual(self.replies, ["done"])
        self.unknown()


if __name__ == "__main__":
    unittest.main()
