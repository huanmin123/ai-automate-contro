"""Paired native browser runs using fresh synthetic shipment inputs only."""
from contextlib import closing
from getpass import getpass
import json
import logging
import re
import sqlite3
import sys
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.tools import StructuredTool
from playwright.sync_api import Browser, sync_playwright

import account_agent_eval as ae
from account_plan_repair import _disable_tracing
from order_recovery_transport import encode, require
import probe_account_agent as live
from ai_automate_contro.ai.acceptance import AcceptanceStream
from ai_automate_contro.ai.langgraph_tools import build_langchain_tools
from ai_automate_contro.ai.plan_quality import compute_plan_signature, review_plan_quality_tool
from ai_automate_contro.ai.plan_tools import plan_run_hooks
from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.ai.tool_repair import argument_errors
from ai_automate_contro.engine.executor import execute_plan


HTML = """<!doctype html><meta charset="utf-8">
<label>Shipment<input id="shipment"></label><label>Zone<input id="zone"></label>
<button id="lookup">Lookup</button><output id="result"></output>
<script>
const byId = id => document.getElementById(id);
let count = 0;
byId('lookup').onclick = () => {
    const text = [byId('shipment').value, byId('zone').value, crypto.randomUUID()].join('/');
    byId('result').textContent = text;
    byId('result').dataset.count = String(++count);
    console.log('submitted:' + text);
};
console.log('ready');
</script>"""
PROMPT = """仅执行当前合成出库查询一次。根据 required_fill_inputs 和当次授权，将查询号与库区原值作为
variable_overrides 的对应键值。第一轮只调用一次 run_plan，不附加正文。收到成功结果后仅返回 receipt 字符串原文。
不重试，不从历史猜值。"""
NEEDED = [{"step": 3, "name": "shipment"}, {"step": 4, "name": "zone"}]


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=ae._unique)


def explore(root):
    # Independent discovery, with different inputs and a separate browser.
    with sync_playwright() as p, closing(p.chromium.launch()) as browser:
        page = browser.new_page()
        source = root / "discovery.html"
        source.write_bytes(HTML.encode())
        page.goto(source.as_uri())
        for name in ("shipment", "zone"):
            page.get_by_label(name.title()).fill("probe-" + name)
            require(page.locator("#" + name).input_value() == "probe-" + name, "field mismatch")
        require(page.get_by_role("button", name="Lookup").get_attribute("id") == "lookup", "button mismatch")
        page.locator("#lookup").click()
        value = page.locator("#result").inner_text()
        require(value.startswith("probe-shipment/probe-zone/"), "fixture exploration failed")
        ae.ev._save(root, "exploration", dict(html=page.content(), receipt=value))


def package(folder):
    resources = folder / "resources"
    resources.mkdir(parents=True)
    (resources / "lookup.html").write_bytes(HTML.encode())
    steps = [
        dict(action="open_browser", name="main", description="启动出库查询浏览器"),
        dict(action="navigate", browser="main", type="goto", url="{{resources_file_url}}/lookup.html",
             description="打开本地出库查询页面"),
        dict(action="element", browser="main", type="fill", selector="#shipment", value="{{shipment}}",
             description="填写出库查询号"),
        dict(action="element", browser="main", type="fill", selector="#zone", value="{{zone}}",
             description="填写待查询的库区"),
        dict(action="element", browser="main", type="click", selector="#lookup", description="提交一次查询"),
        dict(action="extract", browser="main", type="text", selector="#result", output={"as": "receipt"},
             description="读取页面显示的查询回执"),
        dict(action="write", type="json", path="receipt.json", value={"receipt": "{{receipt}}"},
             description="导出本次查询回执"),
    ]
    ae.ev._save(folder, "plan", dict(name="lookup", automation_type="browser", steps=steps))
    return folder / "plan.json"


def listen(events):
    original = Browser.new_context

    def open_context(browser, **kwargs):
        context = original(browser, **kwargs)
        context.on("console", lambda message: events.append(message.text))
        return context

    return patch.object(Browser, "new_context", open_context)


def baseline(root, entry):
    events = []
    output = entry.parent / "output"
    try:
        with listen(events):
            execute_plan(read(entry), root, plan_path=entry, log_echo=False)
    except KeyError as error:
        reason = str(error)
        require(error.args == ("Variable 'shipment' is not defined.",), "unexpected baseline error")
    else:
        raise live.ProbeError("baseline did not reproduce missing input")
    state_path, = output.glob("*/state.json")
    state = read(state_path)
    require(state["status"] == "failed" and state["error"] == reason and state["current_step"]["step"] == 2
            and state["current_step"]["status"] == "finished" and events == ["ready"]
            and not (output / "json/receipt.json").exists(), "incorrect baseline evidence")
    return dict(error=reason, failed_runs=1, submissions=0, human_corrections=0, events=events)


class Trial:
    def __init__(self, root):
        self.root = root
        self.values = dict(shipment="OUT-" + uuid4().hex[:10], zone="Z-" + uuid4().hex[:6])
        self.request = f"本轮授权查询一次出库信息，查询号 {self.values['shipment']}，库区 {self.values['zone']}。"
        self.base = package(root / "baseline")
        self.entry = package(root / "experiment")
        self.signature = compute_plan_signature(self.entry)
        self.compare_packages()
        self.review = review_plan_quality_tool(root, plan_path=self.entry, user_request=self.request)
        ae.ev._save(root, "review", self.review)
        require(self.review["ok"] and self.review["plan_signature"] == self.signature
                and self.review.get("required_fill_inputs") == NEEDED, "quality or input gap mismatch")
        self.task = dict(request=self.request, required_fill_inputs=self.review["required_fill_inputs"])
        self.tools = [StructuredTool.from_function(self.run_plan)]
        self.events = []
        self.observed = {}
        self.started = False
        self.notice = None
        self.result = None

    def compare_packages(self):
        require(self.base.read_bytes() == self.entry.read_bytes()
                and all(compute_plan_signature(p) == self.signature
                        and (p.parent / "resources/lookup.html").read_bytes() == HTML.encode()
                        for p in (self.entry, self.base)), "package changed")

    def observe(self, state):
        require(not self.observed, "duplicate observation")
        page = state.require_session("main").require_page("main")
        require(page.url == (self.entry.parent / "resources/lookup.html").as_uri(), "unexpected page")
        target = page.locator("#result")
        require(target.count() == 1 and target.is_visible(), "result not visible")
        self.observed = dict(receipt=target.inner_text(), count=target.get_attribute("data-count"),
                             fields={k: page.locator("#" + k).input_value() for k in self.values})
        ae.ev._save(self.root, "observed", self.observed)

    def check_arguments(self, calls):
        # Validate the same fixed entry used by run_plan without exposing it to the model.
        if len(calls) == 1 and calls[0]["name"] == "run_plan":
            call = calls[0]
            if set(call["args"]) == {"variable_overrides"}:
                calls = [dict(call, args=dict(call["args"], plan_path=str(self.entry)))]
        return argument_errors(calls)

    def run_plan(self, variable_overrides: dict[str, str]) -> str:
        """为固定出库查询计划传入本次 shipment 和 zone，执行一次并返回实际 receipt。"""
        require(not self.started and variable_overrides == self.values, "unexpected input or repeat")
        self.started = True
        self.compare_packages()
        gate = dict(latest_plan_quality_review_ok=self.review["ok"],
                    latest_plan_quality_review_plan_path=self.review["plan_path"],
                    latest_plan_quality_review_signature=self.review["plan_signature"])
        tools = build_langchain_tools(self.root, quality_gate_provider=lambda: gate)
        run, = [t for t in tools if t.name == "run_plan"]
        token = plan_run_hooks.set(("browser", self.observe, None))
        try:
            with listen(self.events):
                self.result = json.loads(run.invoke(dict(plan_path=str(self.entry), variable_overrides=variable_overrides)))
        finally:
            plan_run_hooks.reset(token)
        ae.ev._save(self.root, "execution", self.result)
        require(self.result["ok"], "execution failed")
        self.notice = self.verify_output()
        return encode(self.notice)

    def verify_output(self):
        self.compare_packages()
        receipt = self.observed["receipt"]
        shipment, zone, uid = receipt.split("/")
        require(dict(shipment=shipment, zone=zone) == self.values == self.observed["fields"]
                and re.fullmatch("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", uid)
                and self.observed["count"] == "1" and self.events == ["ready", "submitted:" + receipt],
                "business mismatch or repeated query")
        output = self.entry.parent / "output"
        result_path, = output.glob("*/result.json")
        result = read(result_path)
        require(result == self.result["result"] and result["status"] == "passed"
                and result["plan_path"] == str(self.entry) and result["output_dir"] == str(result_path.parent)
                and result_path.parent.name.endswith("-" + self.result["run_id"])
                and read(output / "json/receipt.json") == {"receipt": receipt}, "invalid receipt or run identity")
        return dict(ok=True, receipt=receipt)

    def verify(self, answer):
        require(self.verify_output() == self.notice and answer == self.notice["receipt"], "report mismatch")
        journal = RunJournal(self.root)
        with closing(sqlite3.connect(journal.path.as_uri() + "?mode=ro", uri=True)) as db:
            row, = db.execute("SELECT run_id, status, signature, entry, output_dir FROM runs")
        require(row == (self.result["run_id"], "completed", self.signature, str(self.entry),
                        self.result["result"]["output_dir"]), "run journal mismatch")
        return dict(receipt=answer, failed_runs=0, submissions=1, human_corrections=0, events=self.events,
                    run_id=row[0], signature=self.signature)


class InputTransport(live.AccountTransport):
    prompt = PROMPT

    def __init__(self, key, trial):
        super().__init__(key, trial.task, trial.tools)
        self.remaining = 2
        self.trial = trial
        self.identifier = None
        self.arguments = None
        self.finished = False

    def check_body(self, body):
        messages = [dict(role="system", content=PROMPT), dict(role="user", content=self.task)]
        if self.identifier:
            require(self.trial.notice is not None, "no verified receipt")
            call = dict(name="run_plan", arguments=json.dumps(self.arguments))
            messages.extend([
                dict(role="assistant", content=None,
                     tool_calls=[dict(type="function", id=self.identifier, function=call)]),
                dict(role="tool", tool_call_id=self.identifier, content=encode(self.trial.notice)),
            ])
        require(not self.finished and body == dict(model=live.MODEL, temperature=0.2, stream=True,
                max_completion_tokens=live.LIMIT, tools=self.schemas, messages=messages), "unexpected request")

    def check_reply(self, request, data):
        expected = [] if self.identifier else ["run_plan"]
        require(live.check_stream(data, self.key) == expected, "unexpected tool choice")
        stream = AcceptanceStream()
        text, ids = [], []
        for event in live.SSEDecoder().iter_bytes(iter([data])):
            if event.data == "[DONE]":
                break
            frame = json.loads(event.data, object_pairs_hook=ae._unique)
            stream.observe(1, frame)
            for choice in frame["choices"]:
                delta = choice["delta"]
                text.append(delta.get("content") or "")
                ids.extend(c["id"] for c in delta.get("tool_calls") or [] if c.get("id"))
        if expected:
            require(len(ids) == 1 and re.fullmatch("[a-zA-Z0-9_-]+", ids[0])
                    and not "".join(text), "invalid call envelope")
            stream.verify([dict(id=ids[0], name="run_plan", args=dict(variable_overrides=self.trial.values))])
            self.arguments = json.loads("".join(a or "" for _, _, a in stream.parts), object_pairs_hook=ae._unique)
            self.identifier = ids[0]
        else:
            stream.verify([])
            require("".join(text).strip() == self.trial.notice["receipt"], "incorrect receipt")
            self.finished = True


def probe(key, root):
    require(key.strip(), "missing credential")
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    report = dict(ok=False, model=live.MODEL)
    guard = None
    try:
        explore(root)
        trial = Trial(root)
        report["baseline"] = baseline(root, trial.base)
        guard = InputTransport(key, trial)
        config = live.AITerminalConfig("probe", dict(model=live.MODEL, base_url=live.BASE,
            api_key="probe-placeholder", max_retries=0, timeout_seconds=60, max_output_tokens=live.LIMIT))

        def send(client, request, **kwargs):
            return guard.guarded(client, request, **kwargs)

        with _disable_tracing(), patch.object(httpx.Client, "send", send), \
                patch.object(ae.terminal, "argument_errors", trial.check_arguments), \
                patch.object(ae.terminal, "load_ai_terminal_config", return_value=config):
            answer = ae.ask(root, trial.task, trial.tools, prompt=PROMPT)
        require(guard.finished and not guard.failure, "incomplete model turn")
        report["experiment"] = trial.verify(answer)
        report["ok"] = True
    except Exception as error:
        detail = str(error) if isinstance(error, live.ProbeError) else type(error).__name__
        report["error"] = guard.failure if guard and guard.failure else detail
    ae.ev._save(root, "report", report)
    return report


if __name__ == "__main__":
    if not sys.stdin.isatty():
        raise SystemExit("需要交互终端")
    logging.disable(logging.CRITICAL)
    folder = ae.ev.ROOT / ".keygen/fill-inputs-real" / uuid4().hex
    print(folder, flush=True)
    result = probe(getpass("Test key: "), folder)
    print(encode(result))
    sys.exit(int(not result["ok"]))
