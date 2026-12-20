"""Bounded serial soak for the local terminal, Chromium, and crash recovery."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

import probe_context_loop as context
import probe_terminal_recovery as recovery
from probe_terminal_loop import check, ev, read, verify


COUNT = 10
INTERVAL = 30
WINDOW = 300
LIMIT = 600


def ledger(root):
    path = root / ".keygen/ai-runs.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM runs ORDER BY rowid")]


def blocked(result, run_id):
    check(result["ok"] is False and result["error_type"] == "RunBlocked"
          and run_id in result["error"], result)


def audit(folder, index):
    long = index % 2 == 0
    root = folder / "browser"
    report = read(root / "report.json")
    check(report["requests"] == ["account"] + ["login-account"] * 3, "unexpected browser requests")
    check(len(list(root.glob("request-*-summary.json"))) == int(long), "compression mismatch")
    check(len(list(root.rglob("result.json"))) == 3, "browser execution count")
    source = root / "plans/accounts/plan.json"
    diff = Path(report["patch"])
    check(diff.parent.parent == source.parent / "output/debug" and diff.stat().st_size, diff)
    check(source.read_bytes() == (diff.parent / "source-copy/plan.json").read_bytes(), "source changed")
    copy = diff.parent / "injected-plan/plan.json"
    plan = read(source)
    check(plan["steps"][2]["selector"] == "#account", "source selector")
    plan["steps"][2]["selector"] = "#login-account"
    check(read(copy) == plan, "unexpected repair")
    failed, normal, defect = ledger(root)
    check(failed["run_id"] == report["interrupted"] and failed["decision"] == "no_effect"
          and failed["status"] == "unknown" and Path(failed["entry"]) == source, failed)
    check(read(Path(failed["output_dir"]) / "result.json")["status"] == "failed", failed)
    tools = [read(file) for file in sorted(root.glob("tool-*.json"))]
    check([t["name"] for t in tools] == report["tools"], "missing tool result")
    denied, = [t["result"] for t in tools if t["name"] == "run_debug_plan" and not t["result"]["ok"]]
    blocked(denied, failed["run_id"])
    artifacts = [t["result"] for t in tools if t["name"] == "read_output_artifact"]
    check(len(artifacts) == len(report["results"]) == 2, "missing export")
    for delta, (name, record, seed) in enumerate((("normal", normal, ev.BASE), ("defect", defect, ev.ALTERNATE))):
        data = read(root / f"{name}.json")
        check(record == data["record"] and record["status"] == "completed"
              and Path(record["source"]) == source and Path(record["entry"]) == copy, record)
        result = read(Path(record["output_dir"]) / "result.json")
        check(result["status"] == "passed" and result["run_name"] == name, result)
        export = json.loads(artifacts[delta]["content"])
        check(data["export"] == export and data["answer"] == report["results"][delta], name)
        verify(seed, delta, data["page"], export, data["answer"])
    check(read(copy.parent / "output/json/accounts.json") == data["export"], "last export mismatch")

    orders = folder / "orders"
    receipt = read(orders / "report.json")
    records = ledger(orders)
    code = 72 if long else 71
    first = records[0]
    check(receipt["exitcode"] == code and first["run_id"] == receipt["interrupted"]["run_id"]
          and first["status"] == "running", first)
    blocked(receipt["challenge"], first["run_id"])
    if long:
        check(records == [receipt["interrupted"]] and first["decision"] is None, "unsettled entry lost")
    else:
        check(records == [receipt["decision"], receipt["completed"]] and first["decision"] == "no_effect"
              and records[1]["status"] == "completed", "reconciliation mismatch")
        blocked(receipt["replay"], records[1]["run_id"])
    recovery.verify_disk(orders, records[-1], True)
    return dict(index=index, long=long, exitcode=code, answers=report["results"],
                run_ids=[r["run_id"] for r in (failed, normal, defect, *records)])


def main():
    root = ev.ROOT / ".keygen/unattended" / uuid4().hex
    root.mkdir(parents=True)
    print(root, flush=True)
    ev._save(root, "schedule", dict(count=COUNT, interval=INTERVAL, window=WINDOW, limit=LIMIT,
                                   started=datetime.now(timezone.utc).isoformat()))
    start = time.monotonic()
    wait = 0.0
    batches = []

    def elapsed():
        seconds = time.monotonic() - start
        check(seconds <= LIMIT, "observation exceeded time limit")
        return seconds

    def until(target):
        nonlocal wait
        before = elapsed()
        if target > before:
            time.sleep(target - before)
            wait += elapsed() - before

    try:
        for index in range(1, COUNT + 1):
            if batches:
                until(batches[-1]["start"] + INTERVAL)
            offset = elapsed()
            folder = root / f"{index:02}"
            long = index % 2 == 0
            context.run(context.ContextSession(folder / "browser", long=long))
            elapsed()
            recovery.trial(folder / "orders", 72 if long else 71)
            elapsed()
            entry = dict(start=offset, evidence=audit(folder, index), end=elapsed())
            ev._save(folder, "batch", entry)
            batches.append(entry)
            print("audited", index, round(entry["end"] - offset, 2), flush=True)
        until(WINDOW)
        ids = []
        for index, entry in enumerate(batches, 1):
            folder = root / f"{index:02}"
            check(entry == read(folder / "batch.json") and entry["evidence"] == audit(folder, index), "batch drift")
            ids.extend(entry["evidence"]["run_ids"])
        check(len(batches) == COUNT and len(set(ids)) == len(ids), "missing batch or repeated run")
        check(all(b["start"] - a["start"] >= INTERVAL for a, b in zip(batches, batches[1:])), "interval")
        duration = elapsed()
        check(duration >= WINDOW, "short observation")
        ev._save(root, "report", dict(batches=batches, elapsed=duration, waiting=wait, active=duration-wait))
        print("passed", COUNT, duration, wait, flush=True)
    except Exception as exc:
        ev._save(root, "failure", dict(completed=len(batches), error=repr(exc)))
        raise


if __name__ == "__main__":
    main()
