"""Run the terminal agent with isolated browser tools and a scripted offline provider."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import json
from queue import Queue
import sys
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.tools import StructuredTool
from playwright.sync_api import sync_playwright

import account_eval as ev

sys.path.insert(0, str(ev.ROOT / "src"))
from ai_automate_contro.ai import terminal


PROMPT = """在已打开的测试页完成用户要求。只能提交一次。根据可见结果作答。
只返回 JSON 对象，rows 为账户数组，每项含字符串 id 和非负整数 amount。
verdict 取 passed 或 product_defect，delta 是页面总额减行和的有符号整数。"""
THREAD = "evaluation"


class OfflineModel:
    """No fixture access. Derive the next response from incoming messages."""

    def __init__(self):
        self.requests = []

    def reply(self, body):
        messages = body["messages"]
        last = messages[-1]
        if last["role"] == "user":
            return "read_page", {}
        if last["role"] != "tool":
            raise ValueError("expected tool output")
        page = json.loads(last["content"])
        if not page["headers"]:
            task = json.loads(next(m["content"] for m in messages if m["role"] == "user"))
            return "submit_login", {label.lower(): task["inputs"][label.lower()] for label in page["labels"]}
        keys = page["headers"]
        rows = []
        for cells in page["table"]:
            if cells:
                record = dict(zip(keys, cells, strict=True))
                rows.append(dict(id=record["id"], amount=int(record["amount"])))
        total = int(page["total_text"][0].split("=")[1])
        delta = total - sum(row["amount"] for row in rows)
        return json.dumps(dict(rows=rows, verdict="product_defect" if delta else "passed", delta=delta))

    def send(self, request, **kwargs):
        body = json.loads(request.content)
        self.requests.append(body)
        response = self.reply(body)
        number = len(self.requests)
        if isinstance(response, tuple):
            name, args = response
            call = dict(index=0, type="function", id=f"call_{number}",
                        function=dict(name=name, arguments=json.dumps(args)))
            delta = dict(role="assistant", tool_calls=[call])
            finish = "tool_calls"
        else:
            delta = dict(role="assistant", content=response)
            finish = "stop"
        head = dict(id=f"offline_{number}", object="chat.completion.chunk", model="offline", created=1)
        frames = [
            dict(head, choices=[dict(index=0, delta=delta, finish_reason=None)]),
            dict(head, choices=[dict(index=0, delta={}, finish_reason=finish)]),
        ]
        sse = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"
        return httpx.Response(200, request=request, content=sse, headers={"content-type": "text/event-stream"})


def _tools(queue):
    def dispatch(values):
        result = Future()
        queue.put((values, result))
        return json.dumps(result.result(), ensure_ascii=False)

    def read_page() -> str:
        """读取当前页面可见的表单标签、按钮、表格和总额。"""
        return dispatch(None)

    def submit_login(account: str, password: str, token: str) -> str:
        """填写三项登录输入并提交，返回可见页面。只能提交一次。"""
        return dispatch(dict(Account=account, Password=password, Token=token))

    return [StructuredTool.from_function(fn) for fn in (read_page, submit_login)]


def _invoke(root, task, queue, model):
    service = dict(model="offline", base_url="https://offline.invalid/v1", api_key="offline",
                   max_retries=0, graph_recursion_limit=24)
    (root / "plans").mkdir(parents=True)
    ev._save(root / "plans", "config", dict(ai_services=dict(default=service)))
    (root / "plan.config").write_text('{"default_ai_config_dir":"plans"}', encoding="utf8")
    with patch.object(httpx.Client, "send", side_effect=model.send):
        return ask(root, task, _tools(queue))


def ask(root, task, tools, *, prompt=PROMPT):
    with patch.object(terminal, "build_langchain_tools", return_value=tools), \
            patch.object(terminal, "build_system_prompt", return_value=prompt):
        agent = terminal.AITerminal(root, thread_id=THREAD)
    with closing(agent):
        return agent.ask_once(json.dumps(task, ensure_ascii=False))["assistant_message"]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复 JSON 字段")
    return result


def _candidate(root, task, tools, model, invoke):
    # LangGraph tools may execute on worker threads. Only the owner touches Playwright.
    queue = Queue()
    submitted = False
    with ThreadPoolExecutor(max_workers=1) as pool:
        answer = pool.submit(invoke, root, task, queue, model)
        answer.add_done_callback(lambda _: queue.put(None))
        while (item := queue.get()) is not None:
            values, result = item
            try:
                if values is not None:
                    if submitted:
                        raise RuntimeError("禁止重复提交")
                    submitted = True
                    for label, value in values.items():
                        tools.fill(label, value)
                    tools.submit()
                result.set_result(tools.read())
            except Exception as error:
                result.set_exception(error)
        export = json.loads(answer.result(), object_pairs_hook=_unique)
    if not isinstance(export, dict) or set(export) != {"rows", "verdict", "delta"}:
        raise ValueError("导出结构错误")
    ev._indexed(export["rows"])
    if type(export["delta"]) is not int or export["verdict"] not in ("passed", "product_defect"):
        raise ValueError("无效结论")
    return export


def run_trial(browser, case, folder, model, *, invoke=_invoke):
    started = monotonic()
    root = folder / "agent"
    verdict = None

    def candidate(task, tools):
        nonlocal verdict
        export = _candidate(root, task, tools, model, invoke)
        verdict = export["verdict"]
        return export

    score = ev.run_case(browser, case, folder, candidate)
    result = dict(ok=score["ok"], score=score, verdict=verdict,
                  elapsed_ms=round((monotonic() - started) * 1000))
    ev._save(folder, "trial", result)
    return result


def summarize(groups):
    trials = [(case, trial) for case, group in groups.items() for trial in group]
    return dict(
        ok=all(t["ok"] for _, t in trials),
        first_pass_rate=sum(g[0]["score"]["ok"] for g in groups.values()) / len(groups),
        consecutive_pass_rate=sum(all(t["score"]["ok"] for t in g) for g in groups.values()) / len(groups),
        false_alarms=sum(case != "defect" and t["verdict"] == "product_defect" for case, t in trials),
        missed_defects=sum(case == "defect" and t["verdict"] == "passed" for case, t in trials),
        invalid=sum(t["verdict"] is None for _, t in trials),
        elapsed_ms=sum(t["elapsed_ms"] for _, t in trials),
        human_interventions=0,
    )


def main():
    root = ev.ROOT / ".keygen/account-agent-eval" / uuid4().hex
    root.mkdir(parents=True)
    with sync_playwright() as playwright, closing(playwright.chromium.launch()) as browser:
        groups = {case: [run_trial(browser, case, root / case / str(i), OfflineModel()) for i in range(1, 4)]
                  for case in ev.CASES}
    summary = summarize(groups)
    ev._save(root, "report", dict(model="offline", summary=summary, groups=groups))
    print(json.dumps(dict(directory=str(root), **summary), indent=2))
    return int(not summary["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
