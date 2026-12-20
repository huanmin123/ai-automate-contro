"""Crash the offline terminal at either side of a real append, then reopen it."""
from contextlib import closing
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

import account_agent_eval as ae
from account_plan_repair import _disable_tracing
from ai_automate_contro.ai import plan_tools
from ai_automate_contro.ai.run_recovery import RunJournal


TASK = "向本地合成订单流水追加一行记录"
PLAN = "plans/orders/plan.json"


def check(ok, detail):
    if not ok:
        raise RuntimeError(str(detail))


def prepare(root):
    folder = (root / PLAN).parent
    folder.mkdir(parents=True)
    service = dict(base_url="http://offline.invalid/v1", model="test-model", api_key="offline",
                   response_format="plain", stream=True, max_retries=0)
    ae.ev._save(root / "plans", "config", dict(ai_services={"default": service}))
    (root / "plan.config").write_text('{"default_ai_config_dir":"plans"}', encoding="utf8")
    resources = folder / "resources"
    resources.mkdir()
    ae.ev._save(resources, "order", dict(identifier=root.name))
    read = dict(action="read", type="json", path="resources/order.json", output={"as": "order"},
                description="读取本批合成订单编号")
    step = dict(action="write", type="text", path="orders.txt", append=True,
                value="{{order.identifier}}" + "\n", description=TASK)
    ae.ev._save(folder, "plan", dict(name="orders", automation_type="browser", steps=[read, step]))


def turn(root, thread):
    model = ae.OfflineModel()
    args = dict(plan_path=str(root / PLAN))
    plan = dict(items=[dict(title=TASK, status="in_progress")])

    def reply(body):
        if len(model.requests) > 1:
            result = body["messages"][-1]
            index = len(model.requests) - 1
            check(result["role"] == "tool" and result["tool_call_id"] == f"call_{index}", result)
            if index < 3:
                check(json.loads(result["content"])["ok"], result)
        return next(replies)

    def send(client, request, **kwargs):
        return model.send(request, **kwargs)

    with _disable_tracing(), patch.object(httpx.Client, "send", send), \
            closing(ae.terminal.AITerminal(root, thread_id=thread)) as agent:
        if agent._work_plan_state().get("goal"):
            plan["progress"] = dict(status="active")
        else:
            plan["goal"] = dict(objective=TASK, acceptance=["流水中只有本批订单的一条记录"])
        replies = iter([("update_work_plan", plan), ("review_plan_quality", dict(args, user_request=TASK)),
                        ("run_plan", args), "done"])
        model.reply = reply
        agent.ask_once(TASK)
    check(len(model.requests) == 4, "unexpected request sequence")
    return json.loads(model.requests[-1]["messages"][-1]["content"])


def crash(root, code):
    execute = plan_tools.execute_plan

    def interrupt(*args, **kwargs):
        if code == 72:
            result = execute(*args, **kwargs)
            check(result.status == "passed", result.error)
        os._exit(code)

    with patch.object(plan_tools, "execute_plan", interrupt):
        turn(root, "original")
    raise RuntimeError("crash point not reached")


def verify_disk(root, record, written):
    output = (root / PLAN).parent / "output"
    ledger = output / "text/orders.txt"
    run = Path(record["output_dir"])
    check(run.parent == output and run.name.endswith("-" + record["run_id"]), record)
    if written:
        check(ledger.read_text(encoding="utf8").splitlines() == [root.name], "ledger mismatch")
        path = run / "result.json"
        check(list(output.glob("*/result.json")) == [path], "unexpected execution")
        result = json.loads(path.read_bytes())
        check(result["status"] == "passed" and Path(result["output_dir"]) == run
              and Path(result["plan_path"]) == root / PLAN, result)
    else:
        check(not ledger.exists() and not run.exists() and not list(output.glob("*/result.json")),
              "unexpected side effect")


def blocked(root, thread, record):
    with patch.object(plan_tools, "execute_plan", wraps=plan_tools.execute_plan) as execute:
        response = turn(root, thread)
        execute.assert_not_called()
    check(response["ok"] is False and response.get("error_type") == "RunBlocked"
          and record["run_id"] in response["error"], response)
    return response


def trial(root, code):
    prepare(root)
    child = multiprocessing.get_context("spawn").Process(target=crash, args=(root, code))
    child.start()
    child.join(90)
    if child.is_alive():
        child.terminate()
        child.join()
        raise TimeoutError("terminal process did not reach crash point")
    check(child.exitcode == code, child.exitcode)
    journal = RunJournal(root)
    record, = journal.pending()
    check(record["status"] == "running" and record["thread_id"] == "original"
          and record["call_id"] == "call_3" and Path(record["source"]) == root / PLAN, record)
    verify_disk(root, record, code == 72)
    report = dict(exitcode=child.exitcode, interrupted=record, challenge=blocked(root, "challenge", record))
    check(journal.pending() == [record], "pending record changed")
    verify_disk(root, record, code == 72)
    if code == 71:
        decision = journal.reconcile(record["run_id"], "no_effect", "Synthetic pre-executor exit 71, no output")
        check(decision["decision"] == "no_effect" and not journal.pending(), decision)
        verify_disk(root, record, False)
        response = turn(root, "authorized")
        check(response["ok"], response)
        completed = journal.get(response["run_id"])
        check(completed["status"] == "completed" and completed["thread_id"] == "authorized"
              and completed["call_id"] == "call_3", completed)
        verify_disk(root, completed, True)
        report.update(decision=decision, completed=completed, replay=blocked(root, "authorized", completed))
        verify_disk(root, completed, True)
        check(journal.get(completed["run_id"]) == completed and not journal.pending(), "replay changed journal")
    ae.ev._save(root, "report", report)


if __name__ == "__main__":
    batch = ae.ev.ROOT / ".keygen/terminal-recovery" / uuid4().hex
    batch.mkdir(parents=True)
    print(batch, flush=True)
    for name, exitcode in (("before", 71), ("after", 72)):
        trial(batch / name, exitcode)
        print(name, "passed", flush=True)
