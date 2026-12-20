"""Check per-line instructions through checkpoints, preflight and model input."""
import unittest

import test_context_budget as budget
import test_work_plan_progress as progress
from ai_automate_contro.ai.prompts.terminal import (
    BROWSER_INSTRUCTIONS, DESKTOP_INSTRUCTIONS, build_system_prompt,
)
from ai_automate_contro.ai.terminal_context import context_system_message


def choose(group):
    return "select_tool_groups", {"groups": [group]}


class PromptLayers(unittest.TestCase):
    send = progress.WorkPlanProgress.send
    turn = progress.WorkPlanProgress.turn
    terminal = budget.ContextBudgetIntegration.terminal
    seed = budget.ContextBudgetIntegration.seed

    def setUp(self):
        progress.WorkPlanProgress.setUp(self)

    def assert_layer(self, selected, hidden):
        content = self.sent[-1]["messages"][0]["content"]
        self.assertTrue(content.startswith(build_system_prompt() + "\n\n" + selected))
        self.assertNotIn(hidden, content)
        if selected == DESKTOP_INSTRUCTIONS:
            web_start = content.index("网页流程取证（仅适用于浏览器执行线）")
            desktop_start = content.index("桌面流程取证（仅适用于桌面执行线）")
            self.assertIn("第一步用 inspect_web_page", content[web_start:desktop_start])
            self.assertNotIn("第一步用 inspect_web_page", content[desktop_start:])
            self.assertIn("优先调用 `inspect_desktop`", content[desktop_start:])
            self.assertIn("更新工具列表和对应执行线的创建细节", content)
        system, _ = self.agent.summary_middleware.request_inputs(self.agent._context_state())
        self.assertEqual(system.content, content)
        actual = self.agent.client_status_snapshot()["context_window"]["last_request"]
        self.assertEqual(actual["system_tokens"], self.agent.context_budget.estimate(system, [], []).system_tokens)

    def test_switch_reopen_and_compress(self):
        self.turn(choose("browser"))
        self.assert_layer(BROWSER_INSTRUCTIONS, DESKTOP_INSTRUCTIONS)
        self.agent.close()
        self.agent = self.terminal()
        self.turn()
        self.assert_layer(BROWSER_INSTRUCTIONS, DESKTOP_INSTRUCTIONS)
        self.turn(choose("desktop"))
        self.assert_layer(DESKTOP_INSTRUCTIONS, BROWSER_INSTRUCTIONS)
        self.seed(self.agent)
        self.replies = ["compressed", "answer"]
        self.agent.ask_once("continue")
        self.assert_layer(DESKTOP_INSTRUCTIONS, BROWSER_INSTRUCTIONS)
        self.assertIn("latest_compression_archive_dir:", self.sent[-1]["messages"][0]["content"])
        self.agent.do_new("another")
        self.turn()
        self.assertEqual(self.sent[-1]["messages"][0]["content"], build_system_prompt())

    def test_preflight_includes_target_instructions(self):
        self.turn(("select_tool_groups", {"groups": []}))
        middleware = self.agent.summary_middleware
        core, _ = middleware.request_inputs(self.agent._context_state())
        target, tools = middleware.request_inputs({"active_tool_groups": ["desktop"]})
        budgeter = self.agent.context_budget
        limit = budgeter.estimate(core, tools, []).total_tokens + 350
        self.assertGreater(budgeter.estimate(target, tools, []).total_tokens, limit)
        self.agent.close()
        self.agent = self.terminal(limit)
        self.turn(choose("desktop"))
        self.assertIn("上下文窗口不足", self.sent[-1]["messages"][-1]["content"])
        self.assertEqual(self.agent._context_state()["active_tool_groups"], [])

    def test_boundaries_do_not_depend_on_line(self):
        core = build_system_prompt()
        for phrase in ("manual_confirm", "真实网站", "inspect_web_page", "inspect_desktop", "强制运行门禁",
                       "补丁前必须用户明确批准", "不能生成无边界", "不能尝试绕过系统隐私授权"):
            self.assertIn(phrase, core)
        for groups in ([], ["debug"], ["schedule"], ["execution", "evidence"]):
            self.assertEqual(context_system_message(core, {"active_tool_groups": groups}).content, core)


if __name__ == "__main__":
    unittest.main()
