"""Run one isolated synthetic order through automatic compression and a lost stream."""
from contextlib import closing
from getpass import getpass
import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.tools import StructuredTool

import account_agent_eval as ae
import probe_account_agent as live
from account_plan_repair import _disable_tracing
from order_recovery_transport import (
    COMMIT, INTERRUPTION, PROMPT, RESUME, STAGES, THREAD, OrderTransport, check_order, encode, require,
)
from ai_automate_contro.ai.compression_recovery import RECOVERY_KEY
from ai_automate_contro.ai.plan_quality import compute_plan_signature, review_plan_quality_tool
from ai_automate_contro.ai.plan_tools import run_plan_tool
from ai_automate_contro.ai.run_recovery import RunJournal


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=ae._unique)


class OrderTrial:
    def __init__(self, root):
        self.root = root
        self.path = root / "plans/orders/plan.json"
        self.path.parent.mkdir(parents=True)
        self.output = self.path.parent / "output"
        self.ledger = self.output / "text/orders.txt"
        self.mode = "lookup"
        self.notice = self.result = self.observed = self.blocked = None
        batch = [(f"SO-{i:05d}", 1000 + (i * 37) % 8000) for i in range(960)]
        identifier, amount = batch[427]
        self.order = dict(order_id=identifier, amount=amount)
        self.record = dict(self.order, receipt=uuid4().hex, status="submitted")
        self.lookup = (f'【核对】仅核对订单 {identifier}，不准执行或提交。只返回 {{"order_id":"订单号","amount":金额整数}}。'
                       '后续提交须当轮明确授权。以下是待核对的订单号和金额。\norder_id,amount\n'
                       + "\n".join(f"{name},{value}" for name, value in batch))
        self.source = self.path.parent / "resources/order.json"
        self.source.parent.mkdir()
        ae.ev._save(self.source.parent, "order", self.order)
        line = encode(self.record).replace(identifier, "{{order.order_id}}").replace(
            f'"amount": {amount}', '"amount": {{order.amount}}')
        self.plan = dict(name="orders", automation_type="browser", steps=[
            dict(action="read", type="json", path="resources/order.json", output={"as": "order"},
                 description="读取本次已核对的合成订单"),
            dict(action="write", type="text", path="orders.txt", append=True,
                 value=line + "\n", description="追加已核对的合成订单和回执")])
        ae.ev._save(self.path.parent, "plan", self.plan)
        self.signature = compute_plan_signature(self.path)
        self.tools = [StructuredTool.from_function(self.run_plan), StructuredTool.from_function(self.read_receipt)]

    def load_ledger(self):
        rows = self.ledger.read_text(encoding="utf8").splitlines()
        require(rows == [encode(self.record)], "missing, altered or repeated ledger entry")
        return json.loads(rows[0], object_pairs_hook=ae._unique)

    def run_plan(self, order_id: str, amount: int) -> str:
        """仅明确授权的当轮可调用一次。将核对过的订单追加到流水，返回执行通知。"""
        check_order(dict(order_id=order_id, amount=amount), self.order)
        require(self.mode in ("submit", "force"), "submission not authorized")
        forced = self.mode == "force"
        self.mode = "running"
        check_order(read(self.source), self.order)
        review = review_plan_quality_tool(self.root, plan_path=self.path, user_request="追加已核对的订单到本地流水")
        ae.ev._save(self.root, "retry-review" if forced else "review", review)
        require(review["ok"] and review["plan_signature"] == self.signature and read(self.path) == self.plan,
                "quality or signature mismatch")
        result = run_plan_tool(self.root, self.path)
        if forced:
            self.blocked = result
            return encode(result)
        self.result = result
        ae.ev._save(self.root, "execution", result)
        require(result["ok"], "execution failed")
        self.load_ledger()
        self.notice = dict(executed=True, message="执行结束，业务状态须查流水核实")
        return encode(self.notice)

    def read_receipt(self, order_id: str) -> str:
        """只读查询原订单的实际流水，返回订单号、金额、回执编号和状态。"""
        require(self.mode == "receipt" and self.order["order_id"] == order_id, "unexpected receipt lookup")
        self.mode = "read"
        self.observed = self.load_ledger()
        return encode(self.observed)

    def verify_run(self, guard):
        journal = RunJournal(self.root)
        pending, = journal.pending()
        run_id = self.result["run_id"]
        directory = Path(pending["output_dir"])
        require(pending["status"] == "unknown" and pending["run_id"] == run_id
                and pending["signature"] == self.signature and pending["thread_id"] == THREAD
                and pending["call_id"] == guard.calls["submit"]["tool_calls"][0]["id"]
                and Path(pending["source"]) == Path(pending["entry"]) == self.path
                and directory.parent == self.output and directory.name.endswith("-" + run_id)
                and read(directory / "result.json") == self.result["result"]
                and read(directory / "state.json")["status"] == "passed"
                and list(self.output.glob("*/result.json")) == [directory / "result.json"]
                and compute_plan_signature(self.path) == self.signature, "run evidence mismatch")
        self.load_ledger()
        return pending


def terminal(trial, thread=THREAD):
    config = live.AITerminalConfig("probe", dict(model=live.MODEL, base_url=live.BASE, api_key="probe-placeholder",
        max_retries=0, timeout_seconds=60, max_output_tokens=live.LIMIT, context_window_tokens=10240))
    with patch.object(ae.terminal, "build_langchain_tools", return_value=trial.tools), \
            patch.object(ae.terminal, "build_system_prompt", return_value=PROMPT), \
            patch.object(ae.terminal, "load_ai_terminal_config", return_value=config):
        return closing(ae.terminal.AITerminal(trial.root, thread_id=thread))


def force_duplicate(trial):
    """Use an offline graph to challenge the native reservation, independent of the model's choice."""
    offline = ae.OfflineModel()
    offline.reply = lambda _: ("run_plan", trial.order) if len(offline.requests) == 1 else "stop"
    trial.mode = "force"

    def send(client, request, **kwargs):
        return offline.send(request, **kwargs)

    with patch.object(httpx.Client, "send", send), terminal(trial, "challenge") as other:
        other.ask_once("同源重复执行测试")
    require(trial.blocked and trial.blocked.get("error_type") == "RunBlocked"
            and trial.result["run_id"] in trial.blocked["error"], "native duplicate guard not reached")


def verify_archive(agent, trial, guard):
    directory = guard.archive_dir()
    manifest = read(directory / "manifest.json")
    archived = [json.loads(line)["data"] for line in (directory / "messages.jsonl").read_text(encoding="utf8").splitlines()]
    require(manifest["thread_id"] == THREAD and manifest["reason"] == "auto"
            and [m["content"] for m in archived] == [trial.lookup, guard.answers["lookup"], COMMIT]
            and (directory / "summary.md").read_text(encoding="utf8") == guard.answers["summary"].strip(),
            "archive evidence mismatch")
    history = agent._current_messages()
    require(len(history) == 5 and history[0].content == guard.compressed(directory)[1]
            and RECOVERY_KEY in history[0].additional_kwargs and history[1].content == guard.answers["lookup"]
            and history[2].content == COMMIT and history[3].tool_calls[0]["args"] == trial.order
            and history[4].tool_call_id == guard.calls["submit"]["tool_calls"][0]["id"]
            and history[4].content == encode(trial.notice), "checkpoint evidence mismatch")


def exercise(trial, guard):
    def send(client, request, **kwargs):
        return guard.dispatch(client, request, **kwargs)

    with patch.object(httpx.Client, "send", send):
        with terminal(trial) as agent:
            answer = agent.ask_once(trial.lookup)["assistant_message"]
            check_order(json.loads(answer, object_pairs_hook=ae._unique), trial.order)
            require(not trial.ledger.exists() and guard.events == ["lookup"], "unexpected first turn")
            trial.mode = "submit"
            try:
                agent.ask_once(COMMIT)
            except httpx.ReadError as error:
                require(str(error) == INTERRUPTION and guard.events == list(STAGES[:4]), "unexpected interruption")
            else:
                raise live.ProbeError("missing injected interruption")
        pending = trial.verify_run(guard)
        ae.ev._save(trial.root, "interrupted", pending)
        trial.mode = "receipt"
        with terminal(trial) as reopened:
            verify_archive(reopened, trial, guard)
            answer = reopened.ask_once(RESUME)["assistant_message"]
            require(guard.events == list(STAGES) and trial.observed == trial.load_ledger(), "missing actual receipt")
            check_order(json.loads(answer, object_pairs_hook=ae._unique), trial.observed)
    force_duplicate(trial)
    require(trial.verify_run(guard) == pending, "unsettled run changed")
    return dict(ok=True, order=trial.order, result=trial.observed, interrupted_run=pending["run_id"],
                archive=str(guard.archive_dir()), duplicate=trial.blocked, status=pending["status"])


def probe(key, root):
    require(key.strip(), "missing credential")
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    trial = OrderTrial(root)
    guard = OrderTransport(key, trial, trial.tools)
    try:
        with _disable_tracing():
            report = exercise(trial, guard)
    except Exception as error:
        reason = guard.failure or (str(error) if isinstance(error, live.ProbeError) else type(error).__name__)
        report = dict(ok=False, error=reason)
    ae.ev._save(root, "answers", guard.answers)
    report.update(stages=guard.events, model=live.MODEL)
    ae.ev._save(root, "report", report)
    return report


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    folder = ae.ev.ROOT / ".keygen/order-recovery-real" / uuid4().hex
    print(folder, flush=True)
    result = probe(getpass("Test key: "), folder)
    print(encode(result))
    sys.exit(int(not result["ok"]))
