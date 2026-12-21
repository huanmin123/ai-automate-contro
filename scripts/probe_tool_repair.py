"""Live, opt-in correction probe. Corrupt two real SSE calls, never the correction."""
from contextlib import chdir, closing
import getpass
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from probe_work_goal import AITerminal, Boundary, langgraph_tools, prepare


READ = "read_project_file_slice"
PATH = "plans/shop/resources/rules.txt"
TASK = (f"请直接调用 {READ} 读取项目内的 {PATH} 全文，文件只有一行。"
        "仅做这一次只读查询，不要调用其他工具。读取成功后请逐字回复该行原文。")
FAULTS = (
    '{"path":"' + PATH + '" "start_line":1}',
    json.dumps({"path": PATH, "start_line": "bad_line"}),
)


class RepairProbe(Boundary):
    def __init__(self, root):
        super().__init__(root)
        self.expected = (root / PATH).read_text(encoding="utf8")
        self.injected = []
        self.reads = 0

    def tool(self, name, root, **options):
        original = super().tool(name, root, **options)

        def invoke(**args):
            self.require(name == READ and Path(args["path"]).resolve() == root / PATH,
                         "仅允许读取合成规则文件")
            self.require(self.count == 3 and not self.reads, "错误调用被派发或已执行操作被重放")
            self.reads += 1
            return original(**args)

        return invoke

    def request(self, client, request, **kwargs):
        self.require(self.count < 4, "纠正后出现额外的模型请求")
        if self.count in (1, 2):
            last = json.loads(request.content)["messages"][-1]
            self.require(last["role"] == "tool" and last["tool_call_id"] == self.injected[-1],
                         "纠正反馈未与失败的工具调用配对")
            feedback = json.loads(last["content"])
            self.require(feedback.get("ok") is False and feedback.get("executed") is False
                         and feedback.get("retryable") is True and feedback.get("error")
                         and feedback.get("error_type") == ("invalid_json" if self.count == 1 else "invalid_arguments"),
                         "未返回可纠正且未执行的错误")
            if self.count == 1:
                self.require(feedback.get("raw_arguments") == FAULTS[0], "缺少原始错误参数")
            else:
                self.require("start_line" in feedback["error"], "字段错误缺少 start_line")
            print("feedback", self.count, last["tool_call_id"], feedback["error"], flush=True)
        response = super().request(client, request, **kwargs)
        if self.count > 2 or not response.is_success:
            return response

        # Keep the provider's ids, names, finish frame and all other deltas.
        with closing(response):
            lines = response.read().decode("utf8").splitlines()
        args = []
        names = []
        ids = []
        finishes = []
        for index, line in enumerate(lines):
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            frame = json.loads(line[5:])
            for choice in frame["choices"]:
                if choice.get("finish_reason"):
                    finishes.append(choice["finish_reason"])
                for call in choice["delta"].get("tool_calls") or []:
                    self.require(call["index"] == 0, "模型返回多项调用，无法定点注入")
                    func = call["function"]
                    ids.append(call.get("id") or "")
                    names.append(func.get("name") or "")
                    if isinstance(func.get("arguments"), str):
                        original = func["arguments"]
                        func["arguments"] = "" if args else FAULTS[self.count - 1]
                        args.append(original)
                        lines[index] = "data: " + json.dumps(frame)
        identifier = "".join(ids)
        self.require(identifier and "".join(names) == READ and finishes == ["tool_calls"],
                     "模型未生成完整的指定工具调用")
        original_args = json.loads("".join(args))
        self.require(Path(original_args["path"]).resolve() == Path(PATH).resolve(), "模型请求了其他文件")
        self.injected.append(identifier)
        print("injected", self.count, identifier, FAULTS[self.count - 1], flush=True)
        return httpx.Response(response.status_code, request=request,
                              headers={"content-type": "text/event-stream"},
                              content="\n".join(lines) + "\n\n")


def main():
    if not os.environ.get("GOAL_PROBE_KEY"):
        os.environ["GOAL_PROBE_KEY"] = getpass.getpass("GOAL_PROBE_KEY: ")
    with TemporaryDirectory() as folder, chdir(folder):
        root = Path.cwd().resolve()
        prepare(root)
        probe = RepairProbe(root)
        with patch.object(httpx.Client, "send", lambda client, request, **kw: probe.request(client, request, **kw)), \
                patch.object(langgraph_tools, "_make_tool_function", probe.tool), \
                closing(AITerminal(root, thread_id="repair")) as agent:
            answer = agent.ask_once(TASK)["assistant_message"]
            probe.require(probe.count == 4 and len(probe.injected) == 2 and probe.reads == 1
                          and probe.expected in answer, "未完成两次纠正、单次执行与全文核对")
            print("requests", probe.count, "reads", probe.reads, "answer", answer)


if __name__ == "__main__":
    main()
