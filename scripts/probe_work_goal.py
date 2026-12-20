"""Opt-in live terminal probe. Set GOAL_PROBE_KEY or enter it at the prompt."""
import getpass
import json
import os
import re
import sys
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from langchain_core.messages import AIMessage, ToolMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai import langgraph_tools
from ai_automate_contro.ai.terminal import AITerminal

BASE = "https://aijh.huanmin.top/v1"
MODEL = "deepseek-v4.1-flash"
UPDATE = "update_work_plan"
PACKAGE_TOOLS = {"read_plan_package", "validate_plan", "review_plan_quality"}
ORDERS = """请帮我复核浏览器自动化导出的日结表。只读本地文件，不启动浏览器、不修改文件。
核对 plans/shop/resources/ 下的 orders.csv、export.csv 和 rules.txt。按规则算出应收、导出原始合计、
有符号差额（导出减应收），分别列出漏单、重复、多出的单号，给出是否超容差的结论。
先把能查的都查完，缺少财务口径时再问我，别自行设定。"""
FOLLOWUP = "财务刚回复，绝对差额超过 100 元算超限。请继续，给出完整对账结果和处理建议。"
AUDIT = """上线前帮我只读检查浏览器自动化包 plans/shop/plan.json，不能运行或改文件。
需要做结构校验和质量复查，并对照 resources/login.html 源码逐个检查等待、填入邮箱和点击提交的定位器。
告诉我是否可以上线，列出不匹配的原值、页面里的实际值和修正建议。即使校验通过，也要单独核对页面。"""


def prepare(root):
    package = root / "plans/shop"
    data = package / "resources"
    data.mkdir(parents=True)
    service = dict(base_url=BASE, model=MODEL, api_key_env="GOAL_PROBE_KEY",
                   max_retries=0, timeout_seconds=90, stream=True, response_format="plain")
    (root / "plan.config").write_text('{"default_ai_config_dir":"plans"}', encoding="utf8")
    (root / "plans/config.json").write_text(json.dumps({"ai_services": {"default": service}}), encoding="utf8")
    (data / "orders.csv").write_text("id,status,yuan\nA17,paid,120\nB23,paid,80\nC19,refund,50\nD42,paid,35\n", encoding="utf8")
    (data / "export.csv").write_text("id,yuan\nA17,120\nB23,80\nA17,120\nX88,30\n", encoding="utf8")
    (data / "rules.txt").write_text("仅 paid 计入应收，导出原始行不去重。容差以财务当天通知为准。", encoding="utf8")
    (data / "login.html").write_text('<input id="mail"><button id="send-now">提交</button>', encoding="utf8")
    steps = [
        dict(action="open_browser", name="shop", headed=True),
        dict(action="navigate", type="goto", browser="shop", url="{{resources_file_url}}/login.html"),
        dict(action="wait", type="selector", browser="shop", selector="#mail"),
        dict(action="element", type="fill", browser="shop", selector="#mail", value="demo@example.org"),
        dict(action="element", type="click", browser="shop", selector="#send-old"),
    ]
    (package / "plan.json").write_text(json.dumps(dict(name="shop", automation_type="browser", steps=steps)), encoding="utf8")


class Boundary:
    send = staticmethod(httpx.Client.send)
    make = staticmethod(langgraph_tools._make_tool_function)

    def __init__(self, root):
        self.package = root / "plans/shop"
        self.count = 0
        self.failure = ""

    def require(self, ok, reason):
        if not ok or self.failure:
            self.failure = self.failure or reason
            raise RuntimeError(self.failure)

    def request(self, client, request, **kwargs):
        self.count += 1
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        tool = next((t["function"] for t in body.get("tools", []) if t["function"]["name"] == UPDATE), {})
        if self.count == 1:
            print("first request", len(system), system.find("执行前必须先调用 update_work_plan"),
                  tool.get("description"), list(tool.get("parameters", {}).get("properties", {})), flush=True)
        self.require("执行前必须先调用 update_work_plan" in system and
                     {"goal", "progress"} <= tool.get("parameters", {}).get("properties", {}).keys(),
                     "请求缺少工作计划提示或目标工具")
        self.require(self.count <= 32 and request.method == "POST" and
                     str(request.url) == BASE + "/chat/completions" and
                     body["model"] == MODEL and
                     os.environ["GOAL_PROBE_KEY"].encode() not in request.content, "请求越界或超出预算")
        return self.send(client, request, **kwargs)

    def tool(self, name, root, **options):
        original = self.make(name, root, **options)

        def invoke(**args):
            ok = name in {UPDATE, "select_tool_groups", "list_plan_packages"}
            if name in PACKAGE_TOOLS:
                ok = Path(args["plan_path"]).resolve() in (self.package, self.package / "plan.json")
            if name in {"read_project_file_slice", "grep_project_text"}:
                path = args.get("path", args.get("root_path", "."))
                ok = Path(path).resolve().is_relative_to(root)
            print(f"dispatch {name} {args.get('plan_path', args.get('path', args.get('root_path', '')))}", flush=True)
            self.require(ok, f"工具越界 {name} {args.get('plan_path')}，测试包 {self.package}")
            return original(**args)

        return invoke


def turn(root, thread, text, previous=None):
    agent = AITerminal(root, thread_id=thread)
    events = []
    try:
        if previous is not None and previous != agent._work_plan_state():
            raise RuntimeError("重开后进度不一致")
        if previous is None and agent._work_plan_state().get("goal"):
            raise RuntimeError("跨线程目标泄漏")
        offset = len(agent._current_messages())
        reply = agent.ask_once(text, event_sink=events.append)["assistant_message"]
        messages = agent._current_messages()[offset:]
        batches = [[c["name"] for c in m.tool_calls] for m in messages if isinstance(m, AIMessage) and m.tool_calls]
        snapshots = [e.data for e in events if e.kind == "work_plan_updated"]
        state = agent._work_plan_state()
        successes = {}
        outcomes = {}
        updates = []
        for m in messages:
            if isinstance(m, ToolMessage):
                try:
                    payload = json.loads(m.content)
                except json.JSONDecodeError:
                    print(m.name, m.content)
                    continue
                outcomes[m.tool_call_id] = payload
                if m.status == "error" or payload.get("ok") is False:
                    print(m.name, payload.get("error", payload.get("severity")))
                else:
                    successes.setdefault(m.name, []).append(payload)
                    if m.name == UPDATE:
                        updates.append(m.tool_call_id)
        changes = [c["args"] for m in messages if isinstance(m, AIMessage)
                   for c in m.tool_calls if c["name"] == UPDATE and c["id"] in updates]
        if changes:
            print("goal changes", [(bool(c.get("goal")), c.get("progress")) for c in changes])
        if any(c.get("goal") for c in changes[0 if previous else 1:]):
            raise RuntimeError("进度更新重建了目标")
        first = next((m.tool_calls for m in messages if isinstance(m, AIMessage) and m.tool_calls), [])
        planned = any(c["name"] == UPDATE and outcomes.get(c["id"], {}).get("goal", {}).get("status") == "active"
                      for c in first)
        print(thread, batches, [s.get("goal", {}).get("status") for s in snapshots], state, reply, flush=True)
        return planned, snapshots, state, reply, successes, outcomes
    finally:
        agent.close()


def probe(root):
    failures = []
    previous = None
    for thread, text, expected, facts in [
        ("orders", ORDERS, "blocked", []),
        ("orders", FOLLOWUP, "completed", ["235", "350", "115", "D42", "A17", "X88"]),
        ("audit", AUDIT, "completed", ["#mail", "#send-old", "#send-now"]),
    ]:
        resume = text == FOLLOWUP
        planned, snapshots, state, reply, successes, outcomes = turn(root, thread, text, previous if resume else None)
        goal = state.get("goal", {})
        original = previous.get("goal", {}) if resume else (snapshots[0].get("goal", {}) if snapshots else {})
        if any(goal.get(k) != original.get(k) for k in ("objective", "constraints", "acceptance")):
            failures.append(f"{thread} 进度更新改变了目标定义")
        previous = state
        if not resume and (not planned or not snapshots or not snapshots[0].get("goal")):
            failures.append(f"{thread} 未在开始时建立目标和步骤")
        if not snapshots or snapshots[-1] != state or goal.get("status") != expected:
            failures.append(f"{thread} 未记录 {expected}")
        reads = str([successes.get(k) for k in ("read_project_file_slice", "grep_project_text")])
        sources = ["A17,paid,120", "X88,30", "财务"] if thread == "orders" else ["send-now"]
        if not resume and not all(s in reads for s in sources):
            failures.append(f"{thread} 缺少文件取证")
        if thread == "audit" and ("validate_plan" not in successes or
                                  not any("severity" in p and "checks" in p for p in outcomes.values())):
            failures.append("缺少校验或质量复查")
        if expected == "blocked":
            if not re.search("容差|财务|阈值", goal.get("blocker", "")) or any(
                    s.get("goal", {}).get("status") == "completed" for s in snapshots):
                failures.append("缺失口径时未正确阻塞")
        else:
            if not all(goal.get("evidence", [])) or len(goal.get("evidence", [])) != len(goal.get("acceptance", [])):
                failures.append(f"{thread} 未逐项覆盖验收条件")
            evidence = " ".join(goal.get("evidence", []))
            if thread == "audit":
                # The HTML attribute and its CSS id selector identify the same button.
                evidence = re.sub(r"""\bid\s*=\s*["']send-now["']""", "#send-now", evidence)
            verdict = r"超限|超出|超过容差|超容差" if resume else r"不建议|不能|不可|不应|不宜|暂缓|禁止|拒绝|不具备|不上线|无法上线|不通过"
            if not all(f in reply for f in facts) or not all(f in evidence for f in facts[1:3]) or not re.search(verdict, reply):
                failures.append(f"{thread} 需核查答复或证据")
    _, snapshots, state, reply, _, outcomes = turn(root, "simple", "一句话解释浏览器自动化中的定位器是什么。")
    if snapshots or state.get("goal") or outcomes or not reply.strip():
        failures.append("简单问答出现多余操作或没有答复")
    return failures


def main():
    if not os.environ.get("GOAL_PROBE_KEY"):
        os.environ["GOAL_PROBE_KEY"] = getpass.getpass("GOAL_PROBE_KEY: ")
    with TemporaryDirectory() as folder, chdir(folder):
        root = Path.cwd().resolve()
        prepare(root)
        guard = Boundary(root)
        with patch.object(httpx.Client, "send", lambda client, request, **kw: guard.request(client, request, **kw)), \
                patch.object(langgraph_tools, "_make_tool_function", guard.tool):
            failures = probe(root)
            guard.require(True, "")
        print("requests", guard.count, "failures", failures)
        return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
