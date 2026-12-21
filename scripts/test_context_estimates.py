"""Deterministic checks for context estimates and safe boundaries."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_automate_contro.ai.context_budget import ContextBudget
from ai_automate_contro.ai.image_attachments import IMAGE_ATTACHMENTS_METADATA_KEY
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


class Estimates(unittest.TestCase):
    def test_service_config(self):
        self.assertEqual(ContextBudget.from_config({"model": "offline"}), ContextBudget())
        for key in ("context_window_tokens", "max_output_tokens"):
            for value in (None, 0, -1, False, 2.5, "10"):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    ContextBudget.from_config({key: value})
        with self.assertRaisesRegex(ValueError, "max_output_tokens"):
            ContextBudget(context_window_tokens=100, max_output_tokens=100)

    def test_reasoning_effort(self):
        for effort in ("none", "minimal", "low", "medium", "high", "xhigh"):
            self.assertEqual(ContextBudget.from_config(dict(reasoning_effort=effort)).reasoning_effort, effort)
        for effort in (None, False, "auto", 3, [], ""):
            with self.subTest(effort=effort), self.assertRaisesRegex(ValueError, "reasoning_effort"):
                ContextBudget.from_config(dict(reasoning_effort=effort))
        self.assertEqual(ContextBudget.from_config(dict(output_reserve_tokens=10, tokens_per_image=77)),
                         ContextBudget())

    def test_tools_images_and_output(self):
        budget = ContextBudget.from_config(dict(context_window_tokens=8000, tokens_per_image=77,
                                                max_output_tokens=1000))
        system = SystemMessage(content="system prompt")
        tools = [{"type": "function", "function": {"name": "tool", "description": "synthetic"}}]
        raw = HumanMessage(content="look", additional_kwargs={IMAGE_ATTACHMENTS_METADATA_KEY: [{}, {}]})
        expanded = HumanMessage(content=[{"type": "text", "text": "look"},
                                         {"type": "image_url", "image_url": {"url": "x" * 20000}},
                                         {"type": "image_url", "image_url": {"url": "y" * 20000}}])
        estimate = budget.estimate(system, tools, [raw])
        self.assertEqual(estimate, budget.estimate(system, tools, [expanded]))
        self.assertEqual(estimate.image_tokens, 2048)
        self.assertEqual(estimate.reserved_tokens, 1000)
        self.assertGreater(estimate.system_tokens, 0)
        self.assertGreater(estimate.tool_tokens, 0)
        self.assertGreater(estimate.history_tokens, 0)
        self.assertEqual(estimate.total_tokens, 3048 + estimate.history_tokens +
                         estimate.tool_tokens + estimate.system_tokens)
        available = 7000 - estimate.system_tokens - estimate.tool_tokens
        self.assertEqual((estimate.trigger, estimate.keep), (available // 2, available // 4))

    def test_equal_limit_allowed(self):
        messages = [HumanMessage(content="x" * 200)]
        tokens = ContextBudget().estimate(None, [], messages).history_tokens
        ContextBudget(tokens + 1, 1).estimate(None, [], messages).check()
        with self.assertRaisesRegex(ValueError, "上下文"):
            ContextBudget(tokens, 1).estimate(None, [], messages).check()

    def test_cutoff_keeps_tool_pairs_and_latest_turn(self):
        budget = ContextBudget()
        calls = [{"id": str(i), "name": "tool", "args": {}} for i in range(2)]
        history = [HumanMessage(content="old"), AIMessage(content="", tool_calls=calls),
                   ToolMessage(content="x" * 1000, tool_call_id="0"),
                   ToolMessage(content="y" * 100, tool_call_id="1"),
                   AIMessage(content="done"), HumanMessage(content="current")]
        self.assertEqual(budget.cutoff(history, 60), 1)
        self.assertEqual(budget.cutoff(history, 1), 5)
        self.assertEqual(budget.cutoff(history[:4], 1), 0)
        self.assertEqual(budget.cutoff(history, 10000), 0)

    def test_prior_usage_does_not_force_summary(self):
        base = AIMessage(content="ok")
        reported = base.model_copy(update={"usage_metadata": {
            "input_tokens": 99999, "output_tokens": 1, "total_tokens": 100000,
        }})
        budget = ContextBudget()
        self.assertEqual(budget.estimate(None, [], [base]), budget.estimate(None, [], [reported]))


if __name__ == "__main__":
    unittest.main()
