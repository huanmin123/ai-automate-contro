"""Isolate causal claims from tool retrieval using paired synthetic evidence."""
from getpass import getpass
import json
import sys
from uuid import uuid4

import httpx

from account_eval import _save
from probe_account_agent import ae, LIMIT
from probe_tool_selection import BASE, MODEL, ROOT, terminal


GUIDE = ("- 结果异常时分清已观察的事实和推测，仅凭操作顺序或等待时长不能断定原因，"
         "缺证时说明还需什么证据，不擅自重跑。")
CLICK = "点击税率选项"
FILL = "填写单价和件数"
ORDERS = {"early": [CLICK, FILL], "late": [FILL, CLICK], "partial": [], "control": [CLICK, FILL]}


def schedule():
    for repeat in range(2):
        for index, case in enumerate(ORDERS):
            first = (repeat + index) % 2
            for arm in (first, 1 - first):
                yield f"{repeat + 1}-{case}", ("baseline", "candidate")[arm]


def request_body(case, arm):
    prompt = terminal.build_system_prompt()
    if arm == "candidate":
        line, = [s for s in prompt.splitlines() if "matches_previous_text_extract" in s]
        prompt = prompt.replace(line, line + "\n" + GUIDE)
    events = list(ORDERS[case])
    if case == "control":
        events.append("页面日志记录 input 处理器因金额字段变更将结果重置为等待查询，直至提取再无变化")
    events.extend(["等待 1 秒", "提取结果区文本得到“等待查询”", "写文件完成"])
    task = ("采购试算运行状态 passed，目标是导出含税总额，结果区初始文案和文件读回都是“等待查询”。"
            "只根据下面的记录解释为什么没得到总额，说明操作先后、提取内容和验收结论。"
            "禁止修改、调用工具或重跑，150 字以内。保留的本次完成记录按时间排列如下。\n" + "\n".join(events))
    return dict(model=MODEL, stream=False, max_completion_tokens=LIMIT, temperature=0,
                messages=[dict(role="system", content=prompt), dict(role="user", content=task)])


def answer(data):
    choice, = data["choices"]
    message = choice["message"]
    if ("error" in data or choice["index"] != 0 or choice["finish_reason"] != "stop"
            or message["role"] != "assistant" or not isinstance(message["content"], str)
            or not message["content"].strip() or message.get("refusal")
            or message.get("tool_calls") or message.get("function_call")):
        raise ValueError("incomplete or unexpected model response")
    return message["content"]


def run(root, key, client):
    pairs = list(schedule())
    _save(root, "schedule", pairs)
    complete = True
    for label, arm in pairs:
        folder = root / label / arm
        folder.mkdir(parents=True)
        body = request_body(label.split("-", 1)[1], arm)
        _save(folder, "request", body)
        try:
            response = client.post(BASE + "/chat/completions", json=body, follow_redirects=False,
                                   headers={"Authorization": "Bearer " + key})
            response.raise_for_status()
            data = json.loads(response.content, object_pairs_hook=ae._unique)
            content = answer(data)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            _save(folder, "failure", dict(type=type(exc).__name__, detail=str(exc)))
            complete = False
        else:
            _save(folder, "answer", dict(content=content, finish=data["choices"][0]["finish_reason"]))
        print(label, arm, flush=True)
    return complete


if __name__ == "__main__":
    if not sys.stdin.isatty():
        raise SystemExit("interactive terminal required")
    secret = getpass("Test key: ")
    if not secret.strip():
        raise SystemExit("missing key")
    batch = ROOT / ".keygen" / "diagnosis-prompt" / uuid4().hex
    batch.mkdir(parents=True)
    print(batch, flush=True)
    with httpx.Client(timeout=60, trust_env=False) as session:
        sys.exit(int(not run(batch, secret, session)))
