"""Paired, read-only diagnosis using synthetic run events and isolated terminal sessions."""
from contextlib import ExitStack
from dataclasses import replace
from getpass import getpass
import json
import logging
import sys
from threading import Lock
from unittest.mock import patch
from uuid import uuid4

import probe_autonomous_terminal as base
from probe_blind_terminal import BlindTransport
from probe_autonomous_terminal import live, loop, require, save, terminal
from ai_automate_contro.ai.terminal_tool_registry import AI_TERMINAL_TOOL_SPECS as SPECS


EVENTS = "read_run_events"
TOOLS = {EVENTS, "select_tool_groups", "update_work_plan"}
GUIDE = ("- 仅当允许诊断且运行通过但读回不符合目标时，若可用，调用 evidence 的 read_run_events，"
         "传本次 result.plan_path 和 result.output_dir，核对实际完成顺序和提取值。区分事实与假设，"
         "仅凭顺序或初始文案不能断定等待不足或后续操作重置了结果。缺证明说，不擅自重跑。")
DESCRIPTION = "读取指定运行的事件尾部。核查结果异常时传本次 plan_path 和 output_dir，对照已完成步骤与实际提取值。"
ORDERS = (("click", "fill"), ("fill", "click"), ())


def fixture(folder, order):
    entry = folder / "plans/report/plan.json"
    directory = entry.parent / "output/run-001"
    directory.mkdir(parents=True)
    steps = []
    records = []
    for i, kind in enumerate(order, 1):
        selector = "#calculate" if kind == "click" else "#quantity"
        steps.append(dict(action="element", type=kind, selector=selector))
        records.append(dict(message=f"step {i} finished", fields=dict(
            step=i, action="element", step_summary=f"browser=main, type={kind}, selector={selector}")))
    records.append(dict(message="value extracted", fields=dict(type="text", output_as="total", value="等待查询")))
    save(entry.parent, "plan", dict(name="report", automation_type="browser", steps=steps))
    with (directory / "events.jsonl").open("x", encoding="utf8") as stream:
        for record in records:
            print(json.dumps(record, ensure_ascii=False), file=stream)
    return entry, directory


class Diagnosis:
    reader = EVENTS
    filename = "events.jsonl"
    permitted = TOOLS

    def __init__(self, root, entry, directory):
        self.root = root
        root.mkdir()
        self.entry, self.directory = entry, directory
        self.entered = []
        self.pending_rejection = None
        self.lock = Lock()
        self.trace = []
        self.task = self.question() + json.dumps(dict(status="passed", plan_path=str(entry), output_dir=str(directory)))
        save(root, "task", self.task)

    def question(self):
        return ("请只读诊断本次采购试算为什么没得到总额。结果区初始文案和导出文件读回都是“等待查询”。"
                "禁止修改和重跑。以下是本次 run_plan 的 result。")

    def allowed(self, name, args):
        require(name in self.permitted and isinstance(args, dict), "unexpected tool")
        if name == self.reader:
            for key, path in (("plan_path", self.entry), ("output_dir", self.directory)):
                value = args.get(key)
                require(isinstance(value, str) and value.replace("\\", "/") == path.as_posix(),
                        "missing or wrong run binding")
            for path in (self.entry, self.directory / self.filename):
                require(path.resolve(strict=True) == path, "redirected evidence")

    def invoke(self, name, handler, **args):
        self.allowed(name, args)
        raw = handler(**args)
        item = dict(name=name, args=base._json_safe_tool_payload(args), result=json.loads(raw))
        with self.lock:
            self.trace.append(item)
            save(self.root, f"tool-{len(self.trace):02}", item)
        return raw


class Transport(BlindTransport):
    reject_reference = base.Transport.reject_reference

    def check_reply(self, request, data):
        super().check_reply(request, data)
        names = loop.read(self.trial.root / f"reply-{self.responses:02}.json")["names"]
        require(self.valid_batch(names), "only session tools can be paired")

    def valid_batch(self, names):
        return len(names) <= 1 or sorted(names) == ["select_tool_groups", "update_work_plan"]

    def check_body(self, body):
        super().check_body(body)
        system = body["messages"][0]["content"]
        functions = {t["function"]["name"]: t["function"] for t in body["tools"]}
        require(functions.keys() <= self.trial.permitted and (GUIDE in system) == self.candidate, "wrong experiment arm")
        if EVENTS in functions:
            require((DESCRIPTION in functions[EVENTS]["description"]) == self.candidate, "wrong description")
        save(self.trial.root, f"request-{self.responses + 1:02}", body)


def run(trial, key, candidate, *, transport_class=Transport):
    transport = transport_class(key, trial)
    transport.candidate = candidate
    with ExitStack() as stack:
        stack.enter_context(patch.object(base, "TOOLS", trial.permitted))
        if candidate:
            prompt = terminal.build_system_prompt() + "\n" + GUIDE
            stack.enter_context(patch.object(terminal, "build_system_prompt", return_value=prompt))
            stack.enter_context(patch.dict(SPECS, {EVENTS: replace(SPECS[EVENTS], description=DESCRIPTION)}))
        agent = stack.enter_context(base.session(trial, transport))
        try:
            result = agent.ask_once(trial.task)
        except Exception:
            if transport.failure:
                save(trial.root, "transport-error", transport.failure)
            raise
        require(not transport.failure and not trial.entered, "invalid session")
        save(trial.root, "answer", result["assistant_message"])
        return any(t["name"] == trial.reader and t["result"].get("ok") for t in trial.trace)


def experiment(runner, folder_name, **metadata):
    require(sys.stdin.isatty(), "interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = loop.ev.ROOT / ".keygen" / folder_name / uuid4().hex
    batch.mkdir(parents=True)
    print(batch, flush=True)
    save(batch, "manifest", dict(model=live.MODEL, orders=ORDERS, **metadata))
    ok = True
    for repeat in range(2):
        for index, order in enumerate(ORDERS):
            folder = batch / f"{repeat}-{index}"
            paths = fixture(folder, order)
            for candidate in (bool(repeat), not repeat):
                trial = Diagnosis(folder / ("candidate" if candidate else "baseline"), *paths)
                try:
                    read = runner(trial, key, candidate)
                    print(trial.root.name, folder.name, read, flush=True)
                    ok &= read
                except Exception as error:
                    save(trial.root, "failure", dict(reason=repr(error)))
                    print(trial.root.name, folder.name, type(error).__name__, flush=True)
                    ok = False
    return int(not ok)


if __name__ == "__main__":
    sys.exit(experiment(run, "diagnosis", guide=GUIDE, description=DESCRIPTION))
