"""Check per-line instructions through checkpoints, preflight and model input."""
import json
import unittest

import test_context_budget as budget
import test_terminal_requests as support
import test_work_plan_progress as progress
from ai_automate_contro.ai.context_budget import ContextWindowExceeded
from ai_automate_contro.ai.file_search import grep_project_text_tool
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

    def test_default_graph_can_finish_past_128(self):
        self.assertEqual(self.agent._graph_config()["recursion_limit"], 160)
        self.turn(*[choose("browser") for _ in range(34)])
        checkpoint = self.agent.graph.get_state(self.agent._graph_config())
        self.assertGreater(checkpoint.metadata["step"], 128)
        self.assertLessEqual(checkpoint.metadata["step"], 160)
        self.assertIn("本轮图步数即将耗尽", self.sent[-1]["messages"][0]["content"])

    def test_default_graph_still_stops(self):
        from langgraph.errors import GraphRecursionError

        self.replies = [choose("browser")] * 45
        with self.assertRaises(GraphRecursionError):
            self.agent.ask_once("probe")
        checkpoint = self.agent.graph.get_state(self.agent._graph_config())
        self.assertEqual(checkpoint.metadata["step"], 160)
        self.assertTrue(self.replies)

    def test_graph_closing_notice(self):
        marker = "本轮图步数即将耗尽"
        self.agent.graph_recursion_limit = 24
        self.turn(*[choose("browser") for _ in range(5)])
        systems = [r["messages"][0]["content"] for r in self.sent]
        self.assertNotIn(marker, systems[0])
        self.assertIn(marker, systems[-1])
        preview = self.agent.summary_middleware.request_inputs
        state = self.agent._context_state()
        self.assertNotIn(marker, preview(dict(state, remaining_steps=7))[0].content)
        system = preview(dict(state, remaining_steps=6))[0]
        self.assertEqual(system.content, systems[-1])
        actual = self.agent.client_status_snapshot()["context_window"]["last_request"]
        self.assertEqual(actual["system_tokens"], self.agent.context_budget.estimate(system, [], []).system_tokens)
        self.assertNotIn("remaining_steps", self.agent.graph.get_state(self.agent._graph_config()).values)
        self.turn()
        self.assertNotIn(marker, self.sent[-1]["messages"][0]["content"])

    def test_closing_previews_match_actual_request(self):
        from unittest.mock import patch

        middleware = self.agent.summary_middleware
        original = middleware.request_inputs
        previews = []
        def capture(state):
            system, tools = original(state)
            previews.append((system.content, [t.name for t in tools]))
            return system, tools

        with patch.object(middleware, "request_inputs", capture):
            for limit, calls in [(11, 1), (12, 1), (24, 4), (25, 4)]:
                with self.subTest(limit=limit):
                    self.agent.graph_recursion_limit = limit
                    previews.clear()
                    self.turn(*[choose("browser") for _ in range(calls)])
                    sent = (self.sent[-1]["messages"][0]["content"],
                            [t["function"]["name"] for t in self.sent[-1].get("tools", [])])
                    # Last selection preflight and next automatic compression preview.
                    self.assertEqual(len(previews), 1 + 2 * calls)
                    self.assertTrue(previews[-2] == sent, "selection preview differs")
                    self.assertTrue(previews[-1] == sent, "compression preview differs")

    def test_main_plan_overwrite_guidance(self):
        self.turn(("select_tool_groups", {"groups": ["plan"]}))
        tool, = (t["function"] for t in self.sent[-1]["tools"]
                 if t["function"]["name"] == "write_plan_package_file")
        value = tool["parameters"]["properties"]["json_value"]["description"]
        for description in (tool["description"], value):
            self.assertIn("主 plan.json", description)
            self.assertIn("完整对象", description)
            self.assertIn("automation_type", description)
            self.assertIn("不能只传 steps", description)
        self.assertIn("仅支持 overwrite", value)

    def test_handbook_tool_arguments(self):
        self.turn()
        request = self.sent[-1]
        self.assertIn("grep_project_text 用 root_path", request["messages"][0]["content"])
        docs = {t["function"]["name"]: t["function"]["description"] for t in request["tools"]}
        self.assertIn("root_path", docs["grep_project_text"])
        self.assertIn("path", docs["read_project_file_slice"])

    def test_literal_pipe_and_alternatives(self):
        from ai_automate_contro.ai.file_search import grep_project_text_tool

        path = self.root / "choices.txt"
        path.write_text("a|b\na\nb\n", encoding="utf8")
        args = dict(root_path=path.name, pattern="a|b")
        literal = grep_project_text_tool(self.root, **args)
        regex = grep_project_text_tool(self.root, **args, literal=False)
        self.assertEqual([row["line"] for row in literal["matches"]], [1])
        self.assertEqual([row["line"] for row in regex["matches"]], [1, 2, 3])

    def test_specific_run_evidence(self):
        self.turn(("select_tool_groups", {"groups": ["evidence"]}))
        request = self.sent[-1]
        functions = {t["function"]["name"]: t["function"] for t in request["tools"]}
        for name in ("read_run_events", "read_run_log"):
            tool = functions[name]
            self.assertNotIn("output_dir", tool["parameters"]["required"])
            for hint in (tool["description"], tool["parameters"]["properties"]["output_dir"]["description"]):
                self.assertIn("result.output_dir", hint)
                self.assertIn("目录修改时间", hint)
            self.assertIn("result.plan_path", tool["description"])
            self.assertIn("has_earlier=false", tool["description"])
        system = request["messages"][0]["content"]
        preview, _ = self.agent.summary_middleware.request_inputs(self.agent._context_state())
        self.assertEqual(system, preview.content)
        for field in ("按用户指定顺序", "每次只发一个工具调用", "收到回执后", "未变", "复用",
                      "read_run_events", "value extracted", "fields.output_as", "fields.value",
                      "read_output_artifact 完整直读", "无法核实"):
            self.assertIn(field, system)

    def test_artifact_guidance_after_group_selection(self):
        self.turn(("select_tool_groups", {"groups": ["execution", "evidence"]}))
        request = self.sent[-1]
        core = request["messages"][0]["content"]
        self.assertIn("产物核对用 evidence", core)
        self.assertIn("旧文件", core)
        preview, _ = self.agent.summary_middleware.request_inputs(self.agent._context_state())
        for prompt in (core, preview.content):
            self.assertIn("包内生成 output/text/note.txt，读回用回执中的 text/note.txt", prompt)
            self.assertIn("首段已是对应分区名时只计一次", prompt)
            self.assertNotIn("读取 run report/state/artifacts", prompt)
            self.assertIn("按验收条件核对本次运行证据和必要产物", prompt)
            self.assertIn("用户要求或证据有缺口时再查报告或状态", prompt)
            self.assertIn("validate_plan -> review_plan_quality -> 修复直到通过 -> run_plan", prompt)
        docs = {t["function"]["name"]: t["function"]["description"] for t in request["tools"]}
        self.assertIn("result.plan_path", docs["run_plan"])
        self.assertIn("relative_path", docs["read_output_artifact"])
        self.assertIn("路径已知直接", docs["list_output_artifacts"])
        self.assertIn("无变化迹象", docs["read_latest_run_report"])
        artifact = docs["read_output_artifact"]
        self.assertIn("无需额外查报告", artifact)
        self.assertIn("严格按 UTF-8 解码，解码范围内非法字节报错", artifact)
        self.assertIn("截断片段不能当作全文", artifact)
        self.assertIn("content_complete=true 时 content 是文件原文", artifact)
        self.assertIn("交付原文时保留所有字符", artifact)
        self.assertIn("核对实际路径、截断标志和本次写出证据", artifact)

    def test_browser_session_guidance(self):
        self.turn(("select_tool_groups", {"groups": ["plan", "execution"]}))
        core = self.sent[-1]["messages"][0]["content"]
        self.assertIn('["browser","plan","execution"]', core)
        self.assertNotIn("open_browser.name", core)
        self.assertNotIn("常用浏览器字段", core)
        self.assertNotIn("原生禁用状态", core)
        self.assertIn("仅在结果已核实且没有未决事项时", core)
        self.turn(choose("browser"))
        browser = self.sent[-1]["messages"][0]["content"]
        self.assertIn("open_browser.name", browser)
        self.assertIn('"browser":"orders"', browser)
        self.assertIn("常用浏览器字段", browser)
        self.assertIn("原生禁用状态", browser)
        self.assertIn("缺少标记也不保证可用", browser)
        self.assertIn("path 优先填分区内的相对文件名", browser)
        self.assertIn("output.as", browser)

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


class WideSearch(unittest.TestCase):
    setUp = support.TerminalRequests.setUp
    send = support.TerminalRequests.send
    terminal = support.TerminalRequests.terminal

    def prepare_search(self, line):
        path = self.root / "plans/config.json"
        config = json.loads(path.read_bytes())
        config["ai_services"]["default"].update(context_window_tokens=128000, max_output_tokens=4096)
        path.write_text(json.dumps(config), encoding="utf8")
        (self.root / "wide.txt").write_bytes(((line + "\n") * 100).encode())
        self.args = dict(pattern=".", root_path="wide.txt", literal=False, max_matches=100)
        self.replies = [("grep_project_text", self.args), "done"]
        return self.terminal()

    def test_full_search_in_next_request(self):
        line = "   中😀\t" + "甲" * 33 + "   "
        self.prepare_search(line).ask_once("只读检索")
        self.assertEqual(len(self.sent), 2)
        message = self.sent[-1]["messages"][-1]
        self.assertEqual(message["role"], "tool")
        expected = grep_project_text_tool(self.root, **self.args)
        self.assertEqual(len(expected["matches"]), 100)
        for row in expected["matches"]:
            self.assertEqual(row["text"], line)
            self.assertEqual(len(row["submatches"]), len(line))
        self.assertTrue(message["content"] == json.dumps(expected, ensure_ascii=False, separators=(",", ":")))

    def test_oversized_search_still_refused(self):
        agent = self.prepare_search("甲" * 160)
        with self.assertRaises(ContextWindowExceeded):
            agent.ask_once("只读检索")
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
