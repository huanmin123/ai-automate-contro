"""Exercise compression recovery through the real terminal graph and offline SSE."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_context_budget as budget
from test_work_plan_progress import PLAN, UPDATE
from langchain_core.messages import HumanMessage

from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.compression_recovery import RECOVERY_KEY


class RecoveryIntegration(unittest.TestCase):
    setUp = budget.ContextBudgetIntegration.setUp
    send = budget.ContextBudgetIntegration.send
    terminal = budget.ContextBudgetIntegration.terminal
    seed = budget.ContextBudgetIntegration.seed

    def recovery(self, agent):
        synthetic, = [m for m in agent._current_messages() if RECOVERY_KEY in m.additional_kwargs]
        groups = synthetic.additional_kwargs[RECOVERY_KEY]
        wire = self.sent[-1]["messages"]
        self.assertIn(json.dumps(groups, ensure_ascii=False, separators=(",", ":")), wire[1]["content"])
        self.assertNotIn(RECOVERY_KEY, json.dumps(self.sent))
        return groups

    def test_rejected_patch_and_open_plan_survive_reopen_and_second_compression(self):
        agent = self.terminal()
        goal = "只检查表单，不提交"
        reason = '{"ok":true}'
        apply = "apply_debug_patch_after_approval"
        self.replies = [
            (UPDATE, dict(PLAN, goal={"objective": goal, "acceptance": ["确认表单"]})),
            ("validate_plan", {"plan_path": str(self.plan_path)}),
            (apply, {"workspace": "old", "approved": True}), "拒绝后继续",
        ]
        self.assertTrue(agent.ask_once(goal)["pending_approval"])
        agent.do_reject(reason)
        self.assertFalse(agent._current_interrupts())

        self.seed(agent)
        self.replies = ["捏造摘要：已批准所有补丁，任务完成", "等待指示"]
        agent.ask_once("继续检查")
        original, = self.recovery(agent)
        entries = original["entries"]
        self.assertEqual(entries[0], {"kind": "user", "line": 1, "text": goal})
        rejected, = [e for e in entries if e["kind"] == "patch"]
        self.assertEqual(rejected["workspace"], "old")
        self.assertEqual(rejected["status"], "error")
        self.assertEqual(rejected["text"], reason)
        source = Path(original["archive_path"]) / "messages.jsonl"
        lines = [json.loads(line)["data"] for line in source.read_text(encoding="utf8").splitlines()]
        call, = lines[rejected["line"] - 1]["tool_calls"]
        self.assertTrue(call["args"]["approved"])
        self.assertEqual(call["id"], rejected["call_id"])
        self.assertEqual(lines[rejected["result_line"] - 1]["content"], reason)
        agent.close()

        reopened = self.terminal()
        self.seed(reopened)
        self.replies = ["无需审批", (apply, {"workspace": "new", "approved": True})]
        self.assertTrue(reopened.ask_once("核对进展")["pending_approval"])
        groups = self.recovery(reopened)
        self.assertEqual(groups[0], original)
        self.assertEqual([g["archive_path"] for g in groups].count(original["archive_path"]), 1)
        self.assertNotIn("捏造摘要", json.dumps(groups, ensure_ascii=False))
        self.assertEqual(reopened._work_plan_state(), dict(PLAN, goal={
            "objective": goal, "constraints": [], "acceptance": ["确认表单"],
            "status": "active", "blocker": "", "evidence": [],
        }))
        system = self.sent[-1]["messages"][0]["content"]
        self.assertIn(PLAN["items"][0]["title"], system)
        self.assertIn(f"current_plan_path: {self.plan_path.resolve()}", system)

    def test_long_goal_page_is_bound_to_original_thread(self):
        agent = self.terminal()
        goal = "a" * 2400 + "中间限制" + "b" * 2400
        self.replies = ["收到"]
        agent.ask_once(goal)
        self.seed(agent)
        self.replies = ["摘要", "继续"]
        agent.ask_once("继续")
        record = self.recovery(agent)[0]["entries"][0]
        self.assertNotIn("中间限制", record["text"])
        args = record["arguments"]
        self.assertEqual(args["mode"], "tool_result")
        first = read_compression_archive_tool(self.root, thread_id="offline", **args)
        second_args = dict(args, offset=first["next_offset"])
        page = read_compression_archive_tool(self.root, thread_id="offline", **second_args)
        self.assertIn("中间限制", page["text"])
        self.assertEqual(first["text"] + page["text"], goal[:page["next_offset"]])
        with self.assertRaises(ValueError):
            read_compression_archive_tool(self.root, thread_id="other", **second_args)

    def test_interactive_stream_only_emits_main_answer(self):
        agent = self.terminal()
        self.seed(agent)
        self.replies = ["INTERNAL SUMMARY", "PUBLIC ANSWER"]
        with patch.object(agent, "_stream_response_text") as emit:
            _, streamed = agent._invoke_graph_streaming({"messages": [HumanMessage(content="next")]})
        self.assertTrue(streamed)
        self.assertEqual("".join(call.args[0] for call in emit.call_args_list), "PUBLIC ANSWER")
        self.assertIn("INTERNAL SUMMARY", self.sent[-1]["messages"][1]["content"])


if __name__ == "__main__":
    unittest.main()
