"""Check terminal Chat Completions requests and truncation with offline SDK streams."""
import json
import unittest
from unittest.mock import patch

import test_context_budget as budget
import test_terminal_requests as offline
from test_acceptance_stream import change
from ai_automate_contro.ai import terminal
from ai_automate_contro.ai.context_budget import ContextWindowExceeded
from ai_automate_contro.ai.run_recovery import RunJournal


class ModelParameters(unittest.TestCase):
    setUp = offline.TerminalRequests.setUp
    truncated = False

    def send(self, request, **kwargs):
        self.assertEqual(request.url.path, "/v1/chat/completions")
        response = offline.TerminalRequests.send(self, request, **kwargs)
        if self.truncated:
            return change(response, lambda frames: frames[1]["choices"][0].update(finish_reason="length"))
        return response

    def terminal(self, **settings):
        path = self.root / "plans/config.json"
        config = json.loads(path.read_bytes())
        config["ai_services"]["default"].update(max_retries=0, **settings)
        path.write_text(json.dumps(config), encoding="utf8")
        return offline.TerminalRequests.terminal(self)

    def main_request(self, **settings):
        self.replies = ["done"]
        agent = self.terminal(**settings)
        self.assertEqual(agent.ask_once("probe")["assistant_message"], "done")
        body, = self.sent
        self.assertTrue(body["tools"])
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("max_output_tokens", body)
        self.assertEqual(body["max_completion_tokens"], settings.get("max_output_tokens", 4096))
        return body

    def test_default_parameters(self):
        body = self.main_request()
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["temperature"], 0.2)

    def test_codex_chat_with_reasoning(self):
        body = self.main_request(model="gpt-5-codex", reasoning_effort="high", max_output_tokens=1536)
        self.assertEqual(body["model"], "gpt-5-codex")
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertNotIn("temperature", body)

    def test_explicit_temperature_with_reasoning(self):
        body = self.main_request(reasoning_effort="none", temperature=0)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["temperature"], 0)

    def test_first_tool_length_never_dispatched(self):
        agent = self.terminal()
        self.truncated = True
        self.replies = [("run_plan", {"plan_path": str(self.plan_path)})]
        with patch.object(terminal, "plan_call", wraps=terminal.plan_call) as dispatch:
            with self.assertRaisesRegex(ValueError, "模型响应不完整") as raised:
                agent.ask_once("运行计划")
            dispatch.assert_not_called()
        self.assertNotRegex(str(raised.exception), "ai recovery|核实")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("run_plan", [tool["function"]["name"] for tool in self.sent[0]["tools"]])
        self.assertEqual(RunJournal(self.root).pending(), [])

    def test_approval_resume_keeps_limits_and_rejects_truncation(self):
        agent = self.terminal(max_output_tokens=1536, reasoning_effort="low")
        self.replies = [("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True}),
                        ("run_plan", {"plan_path": str(self.plan_path)})]
        self.assertTrue(agent.ask_once("probe")["pending_approval"])
        self.truncated = True
        with patch.object(terminal, "plan_call", wraps=terminal.plan_call) as dispatch:
            with patch.object(agent, "_emit_error") as errors:
                agent.do_reject("do not apply")
            errors.assert_called_once()
            self.assertIn("模型响应不完整", str(errors.call_args.args[0]))
            dispatch.assert_not_called()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1]["max_completion_tokens"], 1536)
        self.assertEqual(self.sent[-1]["reasoning_effort"], "low")
        self.assertEqual(RunJournal(self.root).pending(), [])

    def test_summary_length_preserves_history(self):
        agent = self.terminal(context_window_tokens=32000, max_output_tokens=2048, reasoning_effort="low")
        history = budget.ContextBudgetIntegration.seed(self, agent)
        self.truncated = True
        self.replies = ["short summary"]
        with self.assertRaisesRegex(ValueError, "摘要不完整"):
            agent.ask_once("next")
        summary, = self.sent
        self.assertNotIn("tools", summary)
        self.assertEqual(summary["max_completion_tokens"], 2048)
        self.assertEqual(summary["reasoning_effort"], "low")
        self.assertEqual(agent._current_messages()[:-1], history)
        self.assertEqual(budget.ContextBudgetIntegration.archives(self), [])

    def test_classification_length_ignores_valid_json(self):
        agent = self.terminal(max_output_tokens=512, reasoning_effort="minimal")
        self.replies = ['{"decision":"approve"}', '{"intent":"confirm_current_wait"}'] * 2
        for self.truncated, decision, intent in [
            (False, "approve", "confirm_current_wait"),
            (True, "unclear", "feedback_or_correction"),
        ]:
            self.assertEqual(agent.classify_wait_confirmation_reply("a long phrase to classify"), decision)
            self.assertEqual(agent.classify_active_turn_input("a separate phrase to classify"), intent)
        self.assertEqual(len(self.sent), 4)
        for body in self.sent:
            self.assertEqual(body["max_completion_tokens"], 512)
            self.assertEqual(body["reasoning_effort"], "minimal")

    def test_classification_window_exceeded_before_send(self):
        agent = self.terminal(context_window_tokens=513, max_output_tokens=512)
        self.assertTrue(issubclass(ContextWindowExceeded, ValueError))
        for classify in (agent.classify_wait_confirmation_reply, agent.classify_active_turn_input):
            with self.subTest(classifier=classify.__name__):
                with self.assertRaisesRegex(ContextWindowExceeded, "上下文窗口不足"):
                    classify("a long phrase to classify")
                self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
