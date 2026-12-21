"""Single-page reuse probe. Only the explicit host mode invokes a model."""

import argparse
import json
import re
from pathlib import Path
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "test-plans/basic/extract-table"
URL = (FIXTURE / "resources/table_demo.html").as_uri()
EXPECTED = [{"Name": "Alice", "Role": "Admin"}, {"Name": "Bob", "Role": "Tester"}]
STEPS = {"A": ["inspect", "extract", "write"], "B": ["script"], "C": ["plan"]}


def save(path, value):
    with path.open("x", encoding="utf8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def browse(headers_only):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(URL)
            headers = page.locator("thead th").all_inner_texts()
            require(headers == ["Name", "Role"], "unexpected columns")
            if headers_only:
                return headers
            return [dict(zip(headers, tr.locator("td").all_inner_texts(), strict=True))
                    for tr in page.locator("tbody tr").all()]
        finally:
            browser.close()


def verify(folder, group):
    for step in STEPS[group]:
        require(read(folder / (step + ".json")) == step, "missing step")
    table = folder / "table.json"
    if group == "C":
        package = folder / "fixture"
        run = package / "output/agent-host"
        receipt = read(folder / "receipt.json")
        result = read(run / "result.json")
        require(receipt["request_id"] == "host" and receipt["status"] == result["status"] == "passed"
                and receipt["output_dir"] == result["output_dir"] == str(run)
                and result["plan_path"] == str(package / "plan.json"), "unbound receipt")
        writes = read(run / "write_receipts.json")
        require(writes == dict(items=[dict(type="json", relative_path="json/table.json", append=False)],
                               truncated=False), "missing write receipt")
        table = package / "output/json/table.json"
    require(read(table) == EXPECTED, "incorrect ordered rows")


def execute(folder, step):
    group = read(folder / "group.json")
    steps = STEPS[group]
    index = steps.index(step)
    require(all((folder / (s + ".json")).is_file() for s in steps[:index]), "wrong order")
    save(folder / (step + ".started"), time.time())
    if step == "inspect":
        save(folder / "headers.json", browse(True))
    elif step == "extract":
        require(read(folder / "headers.json") == ["Name", "Role"], "unexpected headers")
        save(folder / "rows.json", browse(False))
    elif step == "write":
        save(folder / "table.json", read(folder / "rows.json"))
    elif step == "script":
        save(folder / "table.json", browse(False))
    else:
        sys.path.insert(0, str(ROOT / "src"))
        from ai_automate_contro.agent import run_plan

        entry = folder / "fixture/plan.json"
        entry.parent.mkdir()
        save(entry, read(FIXTURE / "plan.json"))
        receipt = run_plan(entry, request_id="host", variables={"table_demo_url": URL})
        save(folder / "receipt.json", receipt)
        require(receipt["status"] == "passed", str(receipt))
    save(folder / (step + ".json"), step)
    if step == steps[-1]:
        verify(folder, group)
    print("OK")


def trial(group, host, executable, zcode):
    folder = FIXTURE / "output" / ("host-" + uuid.uuid4().hex[:12])
    folder.mkdir(parents=True)
    save(folder / "group.json", group)
    print(folder, flush=True)
    if host == "local":
        for step in STEPS[group]:
            execute(folder, step)
        return
    commands = [f'python "{Path(__file__).resolve()}" step {step}' for step in STEPS[group]]
    prompt = ("Export the local demo table to JSON. This is a preapproved local test. "
              "Run only the following commands in order in the current directory, each in a separate "
              "shell tool call. No other tools, file inspection, changes or retries. "
              "Stop on any failure. Reply only DONE if all commands print OK, otherwise FAILED.\n"
              + "\n".join(commands))
    if host == "codex":
        args = [executable, "exec", "--ignore-user-config", "--json", "--ephemeral",
                "--sandbox", "workspace-write", prompt]
    else:
        args = [executable, zcode, "--mode", "guarded", "--json",
                "--disallowed-tools", "Edit,Write,Read,WebFetch,WebSearch,Agent,Glob,Grep", "-p", prompt]
    save(folder / "invocation.json", args)
    start = time.monotonic()
    with (folder / "stdout.log").open("xb") as out, (folder / "stderr.log").open("xb") as err:
        try:
            result = subprocess.run(args, cwd=folder, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    timeout=180)
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = None
    report = dict(host=host, group=group, seconds=round(time.monotonic() - start, 3), exit_code=code)
    try:
        verify(folder, group)
        report["artifact_ok"] = True
    except (OSError, ValueError, KeyError) as exc:
        report.update(artifact_ok=False, error=str(exc))
    save(folder / "check.json", report)
    print(json.dumps(report))
    if code is None:
        raise SystemExit("timeout: outcome unknown")
    if code != 0:
        raise SystemExit(code)
    summary = audit(folder)
    save(folder / "audit.json", summary)
    print(json.dumps(summary))
    if not summary["passed"]:
        raise SystemExit(1)


def audit(folder):
    """Check the local host trace separately from the exported data."""
    folder = folder.resolve()
    check = read(folder / "check.json")
    group = read(folder / "group.json")
    require(check["group"] == group, "wrong group")
    expected = [f'python "{Path(__file__).resolve()}" step {step}' for step in STEPS[group]]
    stdout = folder / "stdout.log"
    if check["host"] == "zcode":
        reply = read(stdout)
        session = reply["sessionId"]
        require(re.fullmatch(r"sess_[a-zA-Z0-9_-]+", session), "bad session ID")
        log = Path.home() / ".zcode/cli/rollout" / f"model-io-{session}.jsonl"
        usage = reply["usage"]
        models, calls, trace_ok = [], None, None
        if log.is_file():
            records = [json.loads(line) for line in log.read_text(encoding="utf8").splitlines()]
            require(all(r["sessionId"] == session and r["turnId"] == reply["turnId"]
                        for r in records), "unbound turn")
            calls = [call for r in records for call in r["response"]["toolCalls"]]
            commands = [c["input"].get("command") for c in calls if c["name"] == "Bash"]
            trace_ok = (reply["response"].strip() == "DONE" and commands == expected
                        and len(calls) == len(expected) and len(records) == usage["modelRequestCount"])
            models = sorted({r["response"]["modelId"] for r in records})
        tokens = [usage["inputTokens"], usage["cacheReadTokens"], usage["outputTokens"]]
        require(tokens[0] + tokens[2] == usage["totalTokens"], "usage mismatch")
    else:
        events = [json.loads(line) for line in stdout.read_text(encoding="utf8").splitlines()]
        items = [e["item"] for e in events if e["type"] == "item.completed"]
        calls = [i for i in items if i["type"] not in ("agent_message", "reasoning", "error")]
        trace_ok = (len(calls) == len(expected) and all(
            c["type"] == "command_execution" and c["exit_code"] == 0 and c["status"] == "completed"
            and c["command"].split(" -Command ", 1)[-1].removeprefix('"').removesuffix('"')
            .replace(chr(92) + '"', '"') == cmd for c, cmd in zip(calls, expected)
        ) and any(i.get("phase") == "final_answer" and i.get("text", "").strip() == "DONE" for i in items))
        usage, = [e["usage"] for e in events if e["type"] == "turn.completed"]
        tokens = [usage["input_tokens"], usage["cached_input_tokens"], usage["output_tokens"]]
        models = []
    if check["artifact_ok"]:
        verify(folder, group)
    return dict(host=check["host"], group=group, models=models, trace_ok=trace_ok,
                calls=len(calls) if calls is not None else None,
                passed=bool(trace_ok and check["exit_code"] == 0 and check["artifact_ok"]),
                seconds=check["seconds"], input=tokens[0], cached=tokens[1],
                output=tokens[2], total=tokens[0] + tokens[2])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("step").add_argument("step", choices=sum(STEPS.values(), []))
    subs.add_parser("audit").add_argument("folder", type=Path)
    run = subs.add_parser("trial")
    run.add_argument("group", choices=STEPS)
    run.add_argument("--host", choices=["local", "codex", "zcode"], default="local")
    run.add_argument("--executable", help="Codex native executable or Node.js executable")
    run.add_argument("--zcode", help="absolute path to zcode.cjs")
    args = parser.parse_args()
    if args.action == "audit":
        report = audit(args.folder)
        print(json.dumps(report))
        raise SystemExit(0 if report["passed"] else 1)
    if args.action == "step":
        execute(Path.cwd(), args.step)
    else:
        if args.host == "zcode" and not args.zcode:
            parser.error("provide --zcode")
        trial(args.group, args.host, args.executable or ("node" if args.host == "zcode" else "codex.exe"),
              args.zcode)
