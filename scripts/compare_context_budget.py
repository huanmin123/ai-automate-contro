"""Compare legacy and window-aware compression on identical offline histories."""
from contextlib import closing, nullcontext
from hashlib import sha256
import json
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
import traceback
from unittest.mock import patch

import test_terminal_requests as support
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.session_compression import AITerminalSummarizationMiddleware, archive_messages
from langchain_core.messages.modifier import RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES


# Frozen presentation from eadd7e4, shared by the two offline controls.
LEGACY_PROMPT = """<角色>
AI 终端上下文压缩器
</角色>

<目标>
把对话压成后续 plan 创建、运行、调试和修复仍需要的稳定上下文。
</目标>

<指令>
不要流水账，只保留：
- 用户约束和已经做出的决定
- 当前 plan、调试工作区和运行输出路径
- 已创建或修改的文件
- 仍然重要的错误
- 已执行的验证命令和结果
- 下一步

优先用简洁项目符号；路径、日期、具体结论必须准确。
</指令>

<消息>
{messages}
</消息>
"""


def legacy_message(archive) -> HumanMessage:
    return HumanMessage(
        content=(
            "Here is a compressed summary of the AI terminal conversation to date.\n\n"
            f"{archive.summary}\n\n"
            "Archived full conversation messages are available at:\n"
            f"- messages: {archive.messages_path}\n"
            f"- summary: {archive.summary_path}\n"
            f"- archive_dir: {archive.archive_dir}\n"
        ),
    )


QUESTION = "上次检索的关键词是什么？"
SUMMARY = "已检索关键词 seed。"
RAW = json.dumps(dict(ok=True, matches=[dict(line=i, text="seed " + "x" * 1000) for i in range(40)]))


def history():
    # Complete turns fit the legacy 16k summary input trim individually.
    messages = []
    for index in range(8):
        call = dict(name="grep_project_text", args=dict(pattern="seed"), id=f"seed_search_{index}")
        messages.extend([
            HumanMessage(content="检索 seed。"),
            AIMessage(content="", tool_calls=[call]),
            ToolMessage(content=RAW, name=call["name"], tool_call_id=call["id"]),
            AIMessage(content="完成。", usage_metadata=dict(input_tokens=90000, output_tokens=10, total_tokens=90010)),
        ])
    return messages


def legacy_before_model(self, state, runtime):
    # session_compression.py at eadd7e4, including the inherited cutoff semantics.
    messages = state["messages"]
    self._ensure_message_ids(messages)
    if not self._should_summarize(messages, self.token_counter(messages)):
        return None
    cutoff = self._determine_cutoff_index(messages)
    if cutoff <= 0:
        return None
    prefix, tail = self._partition_messages(messages, cutoff)
    summary = self._create_summary_strict(prefix)
    archive = archive_messages(self.project_root, self.thread_id_provider(), messages, summary=summary, reason="auto")
    return {
        "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), legacy_message(archive), *tail],
        **archive.state_update(),
    }


class Comparison(support.TerminalRequests):
    def send(self, request, **kwargs):
        self.sizes.append(len(request.content))
        return super().send(request, **kwargs)

    def prepare(self):
        self.setUp()

    def measure(self, legacy, report):
        self.sent = []
        self.sizes = report["request_body_bytes"] = []
        self.replies = [SUMMARY, "seed"] if legacy else ["seed"]
        policy = patch.object(AITerminalSummarizationMiddleware, "before_model", legacy_before_model)
        with policy if legacy else nullcontext(), closing(support.AITerminal(self.root, thread_id="offline")) as agent:
            if legacy:
                agent.summary_middleware.summary_prompt = LEGACY_PROMPT
            agent.graph.update_state(agent._graph_config(), {"messages": history()})
            seeded = agent._current_messages()
            report["history_tokens"] = agent.summary_middleware.token_counter(seeded)
            self.assertGreater(report["history_tokens"], 64000)
            self.assertEqual(seeded[-1].usage_metadata["input_tokens"], 90000)
            start = perf_counter()
            try:
                report["answer"] = agent.ask_once(QUESTION)["assistant_message"]
            finally:
                report.update(seconds=perf_counter() - start, total_body_bytes=sum(self.sizes))
            self.assertEqual(report["answer"], "seed")
            self.assertFalse(self.replies)
            self.assertEqual({b["model"] for b in self.sent}, {"test-model"})
            self.assertEqual([bool(body.get("tools")) for body in self.sent], [False, True] if legacy else [True])
            main = self.sent[-1]
            report["main_body_bytes"] = self.sizes[-1]
            self.assertIn(QUESTION, main["messages"][-1]["content"])
            graph = agent._current_messages()
            if legacy:
                self.assertIn(SUMMARY, graph[0].content)
                self.assertTrue(any(SUMMARY in m["content"] for m in main["messages"] if m.get("content")))
                path = Path(agent._context_state()["latest_compression_messages_path"])
                archived = [json.loads(line)["data"]["content"] for line in path.read_text(encoding="utf8").splitlines()]
                self.assertEqual(archived[:len(seeded)], [m.content for m in seeded])
                report["archive_messages"] = len(archived)
            else:
                results = [json.loads(m["content"]) for m in main["messages"] if m["role"] == "tool"]
                folded = results[0]
                self.assertEqual(results, [folded] * 8)
                ref = report["reference"] = folded["_folded"]
                self.assertEqual(ref["tool"], "read_compression_archive")
                self.assertEqual(ref["arguments"]["result_id"], sha256(RAW.encode()).hexdigest())
                self.assertEqual(folded["matches"], json.loads(RAW)["matches"][:2])
                self.assertEqual(graph[:len(seeded)], seeded)

        if not legacy:
            with closing(support.AITerminal(self.root, thread_id="offline")) as reopened:
                self.assertEqual(reopened._current_messages()[2].content, RAW)
                args = ref["arguments"]
                pieces = []
                for offset in range(0, len(RAW), args["limit"]):
                    page = read_compression_archive_tool(self.root, thread_id="offline", **dict(args, offset=offset))
                    pieces.append(page["text"])
                self.assertEqual("".join(pieces), RAW)
                report["pages"] = len(pieces)

        report["tools"] = [tool["function"]["name"] for tool in main["tools"]]
        self.assertIn("read_compression_archive", report["tools"])
        return main["tools"]


def compare(case_type=Comparison, *, prefix="context-budget-", variant="budget", seed=RAW):
    root = Path(__file__).resolve().parents[1] / ".keygen"
    root.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix=prefix, dir=root)) / "report.json"
    print(target, flush=True)
    pairs = []
    report = dict(offline=True, model="test-model", manual_interventions=0,
                  false_positives=None, false_negatives=None, applicability="无异常检测任务",
                  seed_sha256=sha256(seed.encode()).hexdigest(), pairs=pairs)
    for index in range(1, 4):
        case = case_type()
        pair = dict(index=index, passed=False, legacy={})
        pair[variant] = {}
        pairs.append(pair)
        try:
            case.prepare()
            before, after = pair["legacy"], pair[variant]
            tools = case.measure(True, before)
            (case.root / ".keygen").rename(case.root / "control-state")
            case.assertEqual(case.measure(False, after), tools)
            if variant == "budget":
                case.assertLess(after["total_body_bytes"], before["total_body_bytes"])
            pair["passed"] = True
            print(index, before["total_body_bytes"], after["total_body_bytes"], flush=True)
        except Exception:
            pair["error"] = traceback.format_exc()
            print(pair["error"], flush=True)
        finally:
            case.doCleanups()
        report.update(first_pass=pairs[0]["passed"], consecutive_passes=all(p["passed"] for p in pairs))
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return int(not report["consecutive_passes"])


if __name__ == "__main__":
    raise SystemExit(compare())
