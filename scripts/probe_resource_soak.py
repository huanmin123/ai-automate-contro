"""Windows-only extended offline terminal soak with independent on-disk audit."""
import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import traceback
from uuid import uuid4

import probe_unattended as base
from probe_terminal_loop import check, ev, read


COUNT, INTERVAL, WINDOW, LIMIT = 90, 20, 1800, 3000
GROWTH = dict(working_set=256 << 20, private=256 << 20, handles=64, threads=8)
POLICY = dict(count=COUNT, interval=INTERVAL, window=WINDOW, limit=LIMIT, growth=GROWTH)
WARMUP = ("w1", "w2")


class Accounting(ctypes.Structure):
    # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    _fields_ = [("times", ctypes.c_longlong * 4), ("page_faults", wintypes.DWORD),
                ("total", wintypes.DWORD), ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]


@contextmanager
def private_job():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())

    def count():
        info = Accounting()
        if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.active

    try:
        if not kernel.AssignProcessToJobObject(job, wintypes.HANDLE(kernel.GetCurrentProcess())):
            raise ctypes.WinError(ctypes.get_last_error())
        yield count
    finally:
        kernel.CloseHandle(job)


def settled(count):
    until = time.monotonic() + 5
    while True:
        active = count()
        remaining = until - time.monotonic()
        if active == 1:
            check(remaining >= 0, "job settlement observed after 5 seconds")
            return active
        check(remaining > 0, f"job still has {active} active processes")
        time.sleep(min(.05, remaining))


def calibrate(count):
    initial = count()
    with subprocess.Popen([sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.read()"],
                          stdin=subprocess.PIPE) as child:
        live = count()
        child.communicate(timeout=5)
        check(child.returncode == 0, child.returncode)
    states = [initial, live, settled(count)]
    check(states == [1, 2, 1], states)
    return states


def sample(count):
    settled(count)
    command = (
        f"$p = Get-Process -Id {os.getpid()} -ErrorAction Stop; "
        "@{pid=$p.Id;working_set=$p.WorkingSet64;private=$p.PrivateMemorySize64;"
        "handles=$p.HandleCount;threads=$p.Threads.Count} | ConvertTo-Json -Compress"
    )
    data = json.loads(subprocess.check_output(
        ["pwsh.exe", "-NoProfile", "-NonInteractive", "-Command", command], timeout=15))
    return dict(data, active_processes=settled(count))


def validate_sample(data, baseline):
    check(data["pid"] == baseline["pid"] > 0 and data["active_processes"] == 1, data)
    for name, limit in GROWTH.items():
        value = data[name]
        check(type(value) is int and 0 < value <= baseline[name] + limit,
              f"{name}={value}, baseline={baseline[name]}, limit={limit}")


def sources():
    files = {Path(module.__file__).resolve() for module in list(sys.modules.values())
             if getattr(module, "__file__", None) and str(module.__file__).endswith(".py")}
    return {path.relative_to(ev.ROOT).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in sorted(files) if path.is_relative_to(ev.ROOT)}


def summarize(entries, baseline, elapsed, waiting):
    check(len(entries) == COUNT, "missing batch")
    check(WINDOW <= elapsed <= LIMIT and 0 <= waiting <= elapsed, "observation window")
    previous = -INTERVAL
    end = 0
    ids = []
    for index, entry in enumerate(entries, 1):
        evidence = entry["evidence"]
        check(evidence["index"] == index, "batch order")
        check(entry["start"] - previous >= INTERVAL and end <= entry["start"] < entry["end"] <= elapsed,
              "batch timing")
        previous, end = entry["start"], entry["end"]
        validate_sample(entry["resources"], baseline)
        ids.extend(evidence["run_ids"])
    check(len(set(ids)) == len(ids) and all(ids), "duplicate or missing run ID")
    peak = {name: max(entry["resources"][name] for entry in entries) for name in GROWTH}
    return dict(elapsed=elapsed, waiting=waiting, active=elapsed - waiting, runs=len(ids),
                baseline=baseline, first=entries[0]["resources"], last=entries[-1]["resources"], peak=peak)


def reread(root, entries):
    names = [*WARMUP, *(f"{n:02}" for n in range(1, COUNT + 1))]
    check({path.name for path in root.iterdir() if path.is_dir()} == set(names), "batch directories")
    check(len(entries) == len(names), "batch count")
    for i, (name, entry) in enumerate(zip(names, entries)):
        folder = root / name
        index = i + 1 if i < len(WARMUP) else i + 1 - len(WARMUP)
        check(entry == read(folder / "batch.json") and entry["evidence"] == base.audit(folder, index),
              f"batch drift: {name}")
    baseline = entries[1]["resources"]
    for entry in entries[:2]:
        data = entry["resources"]
        validate_sample(data, data)
        check(data["pid"] == baseline["pid"], "warm-up PID changed")
    return baseline


def audit(root):
    check(not (root / "failure.json").exists(), "failed observation")
    schedule = read(root / "schedule.json")
    check(schedule["policy"] == POLICY and schedule["job"] == [1, 2, 1], "invalid schedule")
    report = read(root / "report.json")
    baseline = reread(root, report["batches"])
    check(schedule["pid"] == baseline["pid"], "wrong process")
    summary = report["summary"]
    check(summary == summarize(report["batches"][2:], baseline, summary["elapsed"], summary["waiting"]),
          "summary drift")
    return summary


def run(root, count):
    schedule = dict(policy=POLICY, pid=os.getpid(), job=calibrate(count), platform=platform.platform(),
                    python=sys.version, versions={name: version(name) for name in
                                                 ("playwright", "langchain", "langgraph", "langchain-openai")},
                    head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ev.ROOT, text=True).strip(),
                    started=datetime.now(timezone.utc).isoformat(), sources=sources())
    ev._save(root, "schedule", schedule)
    entries = []
    start = time.monotonic()

    def elapsed():
        seconds = time.monotonic() - start
        check(seconds <= LIMIT, "observation exceeded time limit")
        return seconds

    def batch(name, index, baseline=None):
        offset = elapsed()
        folder = root / name
        long = index % 2 == 0
        base.context.run(base.context.ContextSession(folder / "browser", long=long))
        elapsed()
        base.recovery.trial(folder / "orders", 72 if long else 71)
        elapsed()
        evidence = base.audit(folder, index)
        resources = sample(count)
        entry = dict(start=offset, end=elapsed(), evidence=evidence, resources=resources)
        ev._save(folder, "batch", entry)
        check(resources["pid"] == schedule["pid"], resources)
        validate_sample(resources, baseline or resources)
        entries.append(entry)
        print("audited", name, round(entry["end"], 2), resources, flush=True)

    for index, name in enumerate(WARMUP, 1):
        batch(name, index)
    baseline = entries[-1]["resources"]
    ev._save(root, "observation", dict(started=datetime.now(timezone.utc).isoformat(), sources=sources()))
    waiting = 0.0
    start = time.monotonic()

    def until(target):
        nonlocal waiting
        before = elapsed()
        if target > before:
            time.sleep(target - before)
            waiting += elapsed() - before

    for index in range(1, COUNT + 1):
        if index > 1:
            until(entries[-1]["start"] + INTERVAL)
        batch(f"{index:02}", index, baseline)
    until(WINDOW)
    reread(root, entries)
    settled(count)
    summary = summarize(entries[2:], baseline, elapsed(), waiting)
    ev._save(root, "report", dict(summary=summary, batches=entries, sources=sources()))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, help="recheck a completed observation without running it")
    args = parser.parse_args()
    if args.audit:
        print("audited", audit(args.audit.resolve()))
        return
    root = ev.ROOT / ".keygen/resource-soak" / uuid4().hex
    root.mkdir(parents=True)
    print(root, flush=True)
    try:
        with private_job() as count:
            result = run(root, count)
        print("passed", result)
    except BaseException:
        ev._save(root, "failure", dict(traceback=traceback.format_exc()))
        raise


if __name__ == "__main__":
    main()
