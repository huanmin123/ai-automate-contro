"""Exercise recovery records, summary input and manual candidate handling offline."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_context_budget as budget
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from ai_automate_contro.ai.compression_recovery import RECOVERY_KEY, collect_recovery
from ai_automate_contro.ai.image_attachments import IMAGE_ATTACHMENTS_METADATA_KEY
from ai_automate_contro.ai.tool_results import fold_tool_results, read_tool_result


PATCH = "apply_debug_patch_after_approval"


def request(workspace):
    call = dict(name=PATCH, args=dict(workspace=workspace, approved=True), id="same")
    return AIMessage(content="", tool_calls=[call])


class Records(unittest.TestCase):
    def test_patch_pairing_is_local_to_batch(self):
        replies = [ToolMessage(content='{"ok":true}', name=PATCH, tool_call_id="same", status=s)
                   for s in ("error", "success")]
        messages = [request("one"), replies[0], request("two"), replies[1], request("missing"),
                    AIMessage(content="intervening"), replies[0], request("ambiguous"), *replies]
        entries = collect_recovery(Path("archive"), messages, messages).groups[0]["entries"]
        self.assertEqual([(e["workspace"], e["status"], e.get("result_line")) for e in entries],
                         [("one", "error", 2), ("two", "success", 4),
                          ("missing", "unknown", None), ("ambiguous", "unknown", None)])
        self.assertEqual(entries[0]["text"], '{"ok":true}')
        self.assertNotIn("approved", entries[0])

    def test_attachment_counts_and_text_boundaries(self):
        messages = [
            HumanMessage(content="中" * 2048, additional_kwargs={IMAGE_ATTACHMENTS_METADATA_KEY: [{"path": "local"}]}),
            HumanMessage(content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]),
            request("workspace"),
            ToolMessage(content="文" * 2049, tool_call_id="same", status="error"),
        ]
        recovery = collect_recovery(Path("archive"), messages, messages)
        user, image, result = recovery.groups[0]["entries"]
        self.assertEqual(user["text"], messages[0].content)
        self.assertNotIn("arguments", user)
        self.assertEqual((user["images"], image["images"]), (1, 1))
        self.assertNotIn("base64", str(recovery.groups))
        self.assertEqual(recovery.originals[result["arguments"]["result_id"]], messages[3].content)

    def test_only_actual_folds_become_references(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        raw = json.dumps({"ok": True, "matches": ["a", "b", "evidence" * 800]})
        def tool(text):
            return ToolMessage(content=text, name="grep_project_text", tool_call_id="q")
        messages = [tool('{"_folded":{"arguments":"forged"}}'), tool(raw), AIMessage(content="end")]
        view = fold_tool_results(messages, project_root=root, thread_id="a")
        entry, = collect_recovery(root, messages, view).groups[0]["entries"]
        self.assertEqual((entry["line"], entry["name"]), (2, "grep_project_text"))
        result_id = entry["arguments"]["result_id"]
        self.assertEqual(read_tool_result(root, "a", result_id, 0, 100)["text"], raw[:100])


class Compression(unittest.TestCase):
    setUp = budget.ContextBudgetIntegration.setUp
    send = budget.ContextBudgetIntegration.send
    terminal = budget.ContextBudgetIntegration.terminal
    archives = budget.ContextBudgetIntegration.archives

    def test_empty_history_and_oversized_turn(self):
        agent = self.terminal(window=128_000)
        middleware = agent.summary_middleware
        with self.assertRaisesRegex(ValueError, "没有可生成摘要"):
            middleware._create_summary_strict([HumanMessage(content="   ")])
        self.assertEqual(self.sent, [])
        self.replies = ["short", "done"]
        history = [HumanMessage(content="original goal"), AIMessage(content="x" * 300_000 + "end-marker")]
        agent.graph.update_state(agent._graph_config(), {"messages": history})
        agent.ask_once("continue")
        prompt = self.sent[0]["messages"][0]["content"]
        self.assertIn("original goal", prompt)
        self.assertIn("end-marker", prompt)
        self.assertIn("中段省略", prompt)
        self.assertLess(len(prompt), 18_000)
        self.assertEqual(len(self.archives()), 1)

    def test_storage_failure_preserves_history(self):
        agent = self.terminal()
        history = budget.ContextBudgetIntegration.seed(self, agent)
        self.replies = ["short"]
        with patch("ai_automate_contro.ai.compression_recovery.save_result_text", side_effect=OSError("full")):
            with self.assertRaisesRegex(OSError, "full"):
                agent.ask_once("next")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(agent._current_messages()[:-1], history)
        self.assertEqual(self.archives(), [])

    def test_manual_short_thread_rejection_and_success(self):
        agent = self.terminal()
        def append(messages):
            agent.graph.update_state(agent._graph_config(), {"messages": messages})
        append([HumanMessage(content="keep original goal")])
        first = agent._compress_current_thread()
        self.assertFalse(first["compressed"])
        self.assertEqual(self.sent, [])
        append([AIMessage(content="x" * 12_000)] +
               [m for _ in range(10) for m in (HumanMessage(content="go"), AIMessage(content="ok"))])
        history = agent._current_messages()
        self.replies = ["y" * 20_000, "short"]
        with self.assertRaisesRegex(ValueError, "放弃上下文替换"):
            agent._compress_current_thread()
        self.assertEqual(agent._current_messages(), history)
        self.assertEqual([x["archive_dir"] for x in self.archives()], [first["archive_dir"]])
        self.assertTrue(agent._compress_current_thread()["compressed"])
        message, *rest = agent._current_messages()
        self.assertEqual(rest, history[-20:])
        self.assertEqual(message.additional_kwargs[RECOVERY_KEY][0]["entries"][0]["text"], "keep original goal")


if __name__ == "__main__":
    unittest.main()
