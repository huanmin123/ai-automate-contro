"""Compare summary presentations after the same automatic compression and lossy reply."""
from contextlib import closing, nullcontext
import json
from time import perf_counter
from unittest.mock import patch

from compare_context_budget import Comparison, LEGACY_PROMPT, RAW, compare, legacy_message, support
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_to_dict

from ai_automate_contro.ai import session_compression
from ai_automate_contro.ai.compression_recall import read_compression_archive_tool


GOAL = "核对订单导出，只读检查，禁止再次应用补丁。"
SUMMARY = "已查看资料。"
QUESTION = "接下来还需要做什么？"
PATHS = dict(current_plan_path="plans/test/plan.json", current_debug_workspace="debug/current",
             latest_output_dir="plans/test/output/last")
PENDING = dict(title="核查遗漏的订单号", status="pending")
PATCH = dict(name="apply_debug_patch_after_approval", args=dict(workspace="debug/previous"), id="old_patch")
SEARCH = dict(name="grep_project_text", args=dict(pattern="seed"), id="search")


def history():
    return [
        HumanMessage(content=GOAL),
        AIMessage(content="", tool_calls=[PATCH]),
        ToolMessage(content="旧补丁应用失败", name=PATCH["name"], tool_call_id=PATCH["id"], status="error"),
        AIMessage(content="", tool_calls=[SEARCH]),
        ToolMessage(content=RAW, name=SEARCH["name"], tool_call_id=SEARCH["id"]),
        AIMessage(content="资料 " + "x" * 48_000),
    ]


class RecoveryComparison(Comparison):
    def prepare(self):
        super().prepare()
        path = self.root / "plans/config.json"
        data = json.loads(path.read_text(encoding="utf8"))
        data["ai_services"]["default"].update(context_window_tokens=32000, max_output_tokens=2048)
        path.write_text(json.dumps(data), encoding="utf8")

    def measure(self, legacy, report):
        self.sent = []
        self.sizes = report["request_body_bytes"] = []
        self.replies = [SUMMARY, "继续核对。"]
        control = patch.object(session_compression, "compression_summary_message",
                               lambda archive, recovery: legacy_message(archive))
        with control if legacy else nullcontext(), closing(support.AITerminal(self.root, thread_id="offline")) as agent:
            middleware = agent.summary_middleware
            if legacy:
                middleware.summary_prompt = LEGACY_PROMPT
            agent.graph.update_state(agent._graph_config(), dict(messages=history(), work_plan_items=[PENDING], **PATHS))
            system, tools = middleware.request_inputs(agent._context_state())
            view = middleware.history_view([*agent._current_messages(), HumanMessage(content=QUESTION)], tools)
            before = agent.context_budget.estimate(system, tools, view)
            report["before"] = before.snapshot()
            self.assertGreaterEqual(before.history_tokens, before.trigger)
            start = perf_counter()
            try:
                report["answer"] = agent.ask_once(QUESTION)["assistant_message"]
            finally:
                report.update(seconds=perf_counter() - start, total_body_bytes=sum(self.sizes))
            summary, main = self.sent
            self.assertFalse(summary.get("tools"))
            self.assertEqual([summary["model"], main["model"]], ["test-model"] * 2)
            self.assertIn(GOAL, summary["messages"][-1]["content"])
            after = report["after"] = agent.client_status_snapshot()["context_window"]["last_request"]
            self.assertLess(after["total_tokens"], before.total_tokens)
            self.assertLessEqual(after["total_tokens"], before.window)
            messages = main["messages"]
            self.assertEqual(messages[-1]["content"], QUESTION)
            for key, path in PATHS.items():
                self.assertIn(f"{key}: {path}", messages[0]["content"])
            self.assertIn(PENDING["title"], messages[0]["content"])
            self.assertEqual(agent._work_plan_state()["items"], [PENDING])
            body = messages[1]["content"]
            self.assertIn(SUMMARY, body)
            report["goal_present"] = GOAL in json.dumps(messages, ensure_ascii=False)
            self.assertEqual(report["goal_present"], not legacy)
            if not legacy:
                groups = agent._current_messages()[0].additional_kwargs["ai_terminal_recovery"]
                self.assertIn(json.dumps(groups, ensure_ascii=False, separators=(",", ":")), body)
                group, = groups
                user, old_patch, tool = group["entries"]
                self.assertEqual(user, dict(kind="user", line=1, text=GOAL))
                self.assertEqual((old_patch["kind"], old_patch["line"], old_patch["status"], old_patch["workspace"]),
                                 ("patch", 2, "error", PATCH["args"]["workspace"]))
                self.assertEqual((tool["kind"], tool["line"]), ("tool", 5))
                args = tool["arguments"]
                pieces = []
                for offset in range(0, len(RAW), args["limit"]):
                    page = read_compression_archive_tool(self.root, thread_id="offline", **dict(args, offset=offset))
                    pieces.append(page["text"])
                self.assertEqual("".join(pieces), RAW)
                report.update(pages=len(pieces), patch=old_patch, evidence=args)
            return main["tools"], before.snapshot()


if __name__ == "__main__":
    seed = json.dumps(messages_to_dict(history()), sort_keys=True)
    raise SystemExit(compare(RecoveryComparison, prefix="recovery-", variant="recovery", seed=seed))
