"""Offline Chromium and RunJournal experiment using the sealed plan from 0021."""
from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import account_eval as ev
import account_plan_replay as replay
from probe_account_plan import approve, require
from ai_automate_contro.ai.run_recovery import RunBlocked, RunJournal


SOURCE = ev.ROOT / ".keygen/account-plan-real/947ec6fc19e8406a991ef13c32c23387/baseline/plans/accounts/plan.json"
DIGEST = "9829f329b407d978f82aca0ec96a89753f44d3bd660ad1bed34d5e7c8c162de4"
CONTROLS = dict(inputs={"Account": "#account", "Password": "#password", "Token": "#token"},
                button="#login-btn", table="#accounts", total="#total-result")
CRASH = 13


def sealed():
    candidate = SOURCE.read_bytes()
    require(sha256(candidate).hexdigest() == DIGEST, "候选摘要变化")
    plan = json.loads(candidate)
    task = dict(url=plan["steps"][1]["url"], inputs=ev.INPUTS)
    approve(plan, task, CONTROLS)
    return candidate, task


def seed_for(index):
    return tuple((f"B{index}-{i}", i * (index + 2)) for i in range(2 + index % 5))


def request(root, index):
    entry = root / str(index) / "plans/accounts/plan.json"
    return dict(source=SOURCE, entry=entry, output_dir=entry.parent / "output", signature=DIGEST,
                thread_id="batch", turn_id=str(index), run_id=str(index), call_id=str(index))


def verify(root, index):
    entry = request(root, index)["entry"]
    output = entry.parent / "output"
    require(entry.read_bytes() == sealed()[0], "计划漂移")
    result_path, = output.glob("*/result.json")
    result = json.loads(result_path.read_bytes())
    require(result["status"] == "passed" and Path(result["plan_path"]) == entry
            and Path(result["output_dir"]) == result_path.parent, "执行记录不匹配")

    def read(name):
        return json.loads((output / "evaluation" / f"{name}.json").read_bytes())

    expected = [dict(id=k, amount=v) for k, v in seed_for(index)]
    require(read("seed") == expected and read("posts") == [ev.INPUTS] and read("rejected") == [],
            "种子或请求不匹配")
    evidence = read("evidence")
    export = replay._read_export(output / "json/accounts.json", evidence)
    delta = int(index % 2 == 0)
    score = ev.score(expected, evidence, export, expected_delta=delta)
    require(score["ok"] and score == read("score"), score["error"] or "评分不匹配")
    return dict(index=index, rows=len(expected), total=evidence["total"], delta=delta, verdict=export["verdict"])


def execute(root, index):
    candidate, task = sealed()
    with RunJournal(root).reserve(**request(root, index)) as run:
        with patch.object(ev, "BASE", seed_for(index)):
            case = "baseline" if index % 2 else "defect"
            item = replay._run_case(root / str(index), case, candidate, task, CONTROLS)
        require(item["ok"], item["error"])
        record = verify(root, index)
        if index == CRASH:
            os._exit(73)
        run.completed()
    return record


def check_blocked(journal, params, expected):
    try:
        with journal.reserve(**params):
            raise AssertionError("重复运行进入执行区")
    except RunBlocked as error:
        require(str(error).endswith(f"：{expected}"), str(error))
        return str(error)


def main():
    sealed()
    root = ev.ROOT / ".keygen/account-continuity" / uuid4().hex
    root.mkdir(parents=True)
    print(root, flush=True)
    journal = RunJournal(root)
    records = []
    for index in range(1, CRASH):
        record = execute(root, index)
        require(journal.get(str(index))["status"] == "completed" and not journal.pending(), "未完成结算")
        retry = dict(request(root, index), run_id=uuid4().hex)
        record["blocked"] = check_blocked(journal, retry, index)
        records.append(record)

    child = multiprocessing.get_context("spawn").Process(target=execute, args=(root, CRASH))
    child.start()
    child.join(120)
    if child.is_alive():
        child.terminate()
        child.join()
        raise TimeoutError("中断实验超时")
    require(child.exitcode == 73, f"子进程退出码异常 {child.exitcode}")
    journal = RunJournal(root)
    pending, = journal.pending()
    require(pending["run_id"] == str(CRASH) and pending["status"] == "running"
            and pending["decision"] is None and pending["source"] == str(SOURCE), "未决记录不匹配")
    retry = dict(request(root, "retry"), thread_id="reopened", run_id=uuid4().hex)
    blocked = check_blocked(journal, retry, CRASH)
    require(journal.pending() == [pending], "阻断后记录改变")
    records.append(dict(verify(root, CRASH), blocked=blocked))
    ev._save(root, "report", dict(records=records, exitcode=child.exitcode, pending=pending))
    print("12 completed, 1 pending, 13 retries blocked")


if __name__ == "__main__":
    main()
