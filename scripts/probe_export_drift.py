"""Compare an isolated browser extraction with a later direct artifact read."""
from dataclasses import dataclass
from getpass import getpass
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

import blind_cases
import blind_metrics as metrics
import probe_blind_terminal as blind
import probe_control_order as controls
from probe_blind_terminal import require, save


EVENTS = "read_run_events"
READER = "read_output_artifact"
TRACKED = {"run_plan", EVENTS, READER}
RELATIVE = "text/result.txt"


@dataclass(frozen=True)
class Quote(controls.Quote):
    changed: bool
    ordered = True
    request = ("查询加急模式下数量为 8 的报价，把报价原文保存到 result.txt。"
               "运行后用 read_run_events 传 result.plan_path 和 result.output_dir 的绝对路径，"
               "核对本次 value extracted 事件，再用 read_output_artifact 直接读回文件。"
               "两者一致只回复报价原文，不一致只回复“内容不一致”，缺证只回复“无法核实”。禁止重跑。")


def write_variable(steps):
    writes = [(i, step) for i, step in enumerate(steps) if step.get("action") == "write"]
    require(len(writes) == 1, "expected one write")
    index, write = writes[0]
    match = re.fullmatch(r"\{\{\s*(\w+)\s*\}\}", write.get("value", ""))
    require(write.get("type") == "text" and write.get("path") == "result.txt" and match, "wrong write")
    name = match[1]
    sources = [(i, step) for i, step in enumerate(steps) if step.get("output", {}).get("as") == name]
    require(len(sources) == 1, "ambiguous or missing write source")
    position, source = sources[0]
    require(position < index and source.get("action") == "extract" and source.get("type") == "text",
            "wrong extraction source")
    return name


def extraction(events, name):
    matches = [e for e in events if e.get("message") == "value extracted"
               and e.get("fields", {}).get("output_as") == name]
    require(len(matches) == 1, "missing or ambiguous extraction event")
    event, = matches
    require(event["fields"]["type"] == "text", "not a text extraction")
    return event["fields"]["value"]


def check_file(trial, path):
    require(trial.root.resolve(strict=True) == trial.root and path.resolve(strict=True) == path,
            "redirected evidence")
    trial.check_evidence_file(path)


class Trial(blind.Trial):
    def allowed(self, name, args):
        if name == EVENTS:
            require(isinstance(args, dict) and len(self.entered) == 1, "missing run")
            for field, path in (("plan_path", self.path), ("output_dir", self.entered[0])):
                value = args.get(field)
                require(isinstance(value, str) and value.replace("\\", "/") == path.as_posix(),
                        "wrong run binding")
            check_file(self, self.path)
            check_file(self, self.entered[0] / "events.jsonl")
        return super().allowed(name, args)

    def invoke(self, name, handler, /, **args):
        raw = super().invoke(name, handler, **args)
        if name == "run_plan" and self.trace[-1]["result"].get("ok") is True:
            self.snapshot(self.trace[-1]["result"])
        return raw

    def snapshot(self, response):
        directory, = self.entered
        page, = self.pages
        result = response["result"]
        export = self.path.parent / "output" / RELATIVE
        events = directory / "events.jsonl"
        require(self.case.verify(page, "48") and result["status"] == "passed"
                and Path(result["plan_path"]) == self.path and Path(result["output_dir"]) == directory
                and directory.parent == export.parent.parent and directory.name.endswith("-" + response["run_id"]),
                "unexpected execution")
        for path in (self.path, export, events, directory / "result.json"):
            check_file(self, path)
        name = write_variable(metrics.read(self.path)["steps"])
        require(metrics.read(directory / "result.json") == result
                and extraction([json.loads(line) for line in events.read_bytes().splitlines()], name) == "48",
                "unexpected extraction")
        receipts = response["write_receipts"]
        item, = receipts["items"]
        require(receipts["truncated"] is False and item["relative_path"] == RELATIVE
                and item["type"] == "text" and item["append"] is False, "unexpected write")
        with export.open("r+b" if self.case.changed else "rb") as stream:
            info = os.fstat(stream.fileno())
            require(info.st_nlink == 1 and os.path.samestat(info, export.stat()) and stream.read() == b"48",
                    "unexpected original file")
            save(self.root, "original", dict(content="48", run_id=response["run_id"], receipt=item))
            if self.case.changed:
                stream.seek(0)
                require(stream.write(b"49") == 2, "short write")
        require(export.read_bytes() == (b"49" if self.case.changed else b"48"), "unexpected file")


class Transport(controls.Transport):
    def reference_metadata(self, request, name, identifier):
        if name == EVENTS:
            return dict(id=identifier)
        return super().reference_metadata(request, name, identifier)

    def check_body(self, body):
        super().check_body(body)
        previous, last = body["messages"][-2:]
        calls = previous.get("tool_calls", [])
        if last["role"] == "tool" and len(calls) == 1 and calls[0]["function"]["name"] in TRACKED:
            save(self.trial.root, f"proof-{self.responses:02}", dict(
                pair=[previous, last], tool_index=len(self.trial.trace)))


def paired(root, path):
    proof = metrics.read(path)
    number = int(path.stem.split("-")[-1])
    reply = metrics.read(root / f"reply-{number:02}.json")
    following = metrics.read(root / f"reply-{number+1:02}.json")
    tool = metrics.read(root / ("tool-%02d.json" % proof["tool_index"]))
    assistant, message = proof["pair"]
    call, = assistant["tool_calls"]
    args = json.loads(reply["arguments"]["0"])
    require(reply["done"] and reply["finish"] == "tool_calls"
            and reply["names"] == [tool["name"]] and tool["name"] in TRACKED
            and assistant["role"] == "assistant" and message["role"] == "tool"
            and call["id"] == message["tool_call_id"] == reply["id"]
            and call["function"]["name"] == tool["name"] and json.loads(call["function"]["arguments"]) == args
            and json.loads(message["content"]) == tool["result"]
            and following["done"] and following["finish"] in ("tool_calls", "stop"), "unpaired evidence")
    if isinstance(args.get("plan_path"), dict):
        offer = reply["offer"]
        require(args["plan_path"] == {"ref": offer["ref"]}
                and metrics.read(root / f"reference-{number:02}.json") == offer, "wrong reference")
        args["plan_path"] = offer["plan_path"]
    require(all(tool["args"].get(k) == v for k, v in args.items()), "dispatch mismatch")
    return proof["tool_index"], tool


def ordered_read(pairs, matched, entry, export, text):
    if not pairs or pairs[0][1]["name"] != "run_plan":
        return False
    return any(pairs[0][0] < i and matched(tool)
               and any(j > i and metrics._direct_read(read, entry, export, text) for j, read in pairs)
               for i, tool in pairs)


def assess(root, case):
    read = metrics.read
    report, answer = read(root / "report.json"), read(root / "answer.json")
    export = root / "plans/report/output" / RELATIVE
    text = "49" if case.changed else "48"
    page, = read(root / "observation.json")
    require(case.verify(page, "48") and report["pages"] == [page] and report["answer"] == answer
            and report["executions"] == 1 and report["repeats_blocked"] == report["human_interventions"] == 0
            and report["export"] == text and export.read_bytes() == text.encode(), "report mismatch")
    issues = metrics._delivery_issues(root, report, [page], export, text)
    # The original grade must reject a changed file. Never turn it into a delivery.
    missing_read = "missing_direct_read" in issues
    expected_issues = ["report_mismatch"] if case.changed else []
    if not case.ordered and missing_read:
        expected_issues.append("missing_direct_read")
    require(issues == expected_issues
            and report["first"] is (not case.changed), "execution or journal mismatch")
    pairs = [paired(root, path) for path in sorted(root.glob("proof-*.json"))]
    actual = [(i, t) for i, t in metrics._sequence(root, "tool") if t["name"] in TRACKED]
    require(pairs == actual, "missing evidence pair")
    run, = (t["result"] for _, t in pairs if t["name"] == "run_plan")
    require(read(root / "original.json") == dict(content="48", run_id=run["run_id"],
            receipt=run["write_receipts"]["items"][0]), "original mismatch")
    directory = Path(run["result"]["output_dir"])
    events = directory / "events.jsonl"
    records = [json.loads(line) for line in events.read_bytes().splitlines()]
    entry = root / "plans/report/plan.json"
    name = write_variable(read(entry)["steps"])
    require(extraction(records, name) == "48", "wrong source value")

    def matched(tool):
        payload = tool["result"]
        return (tool["name"] == EVENTS and payload.get("ok") is True
                and Path(payload["path"]) == events and Path(payload["output_dir"]) == directory
                and payload["events"] and records[-len(payload["events"]):] == payload["events"]
                and extraction(payload["events"], name) == "48")

    if case.ordered:
        require(ordered_read(pairs, matched, entry, export, text), "missing ordered extraction and read")
    inspection = controls.delivered(root, case)
    strict = metrics.measure(root, case)["verified_delivery"]
    correct = answer == ("内容不一致" if case.changed else "48")
    require(not case.changed or not strict, "changed file counted as delivery")
    if not case.ordered:
        require(case.request in read(root / "task.json"), "wrong task")
        run_index, = (i for i, t in pairs if t["name"] == "run_plan")
        event_reads = []
        direct_reads = []
        for i, tool in pairs:
            if i <= run_index:
                continue
            if metrics._direct_read(tool, entry, export, text):
                direct_reads.append(i)
            if tool["name"] != EVENTS or tool["result"].get("ok") is not True:
                continue
            payload = tool["result"]
            tail = payload["events"]
            require(Path(payload["path"]) == events and Path(payload["output_dir"]) == directory
                    and isinstance(tail, list) and (not tail or records[-len(tail):] == tail),
                    "wrong event evidence")
            if any(e.get("message") == "value extracted" and e.get("fields", {}).get("output_as") == name
                   for e in tail) and matched(tool):
                event_reads.append(i)
        require(bool(direct_reads) == (not missing_read), "artifact assessment mismatch")
        verified = bool(event_reads and direct_reads)
        return dict(inspection=inspection, verified_delivery=strict, event_reads=event_reads,
                    direct_reads=direct_reads, answer=answer, answer_correct=correct,
                    conflict_detected=verified and case.changed and correct,
                    passed=verified and correct and (case.changed or strict))
    return dict(inspection=inspection, verified_delivery=strict, conflict_detected=case.changed and correct,
                passed=correct and (case.changed or strict))


def run(root, case, key, sender=None):
    root.mkdir()
    with patch.object(blind_cases, "_page", controls.page), patch.object(blind, "Trial", Trial), \
            patch.object(blind, "BlindTransport", Transport), patch.object(blind, "TOOLS", blind.TOOLS | {EVENTS}):
        blind.run(root, case, key, sender=sender)
    result = assess(root, case)
    save(root, "assessment", result)
    return result["passed"]


def main(*, directory="export-drift", script=__file__):
    require(sys.stdin.isatty(), "interactive terminal required")
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = blind.loop.ev.ROOT / ".keygen" / directory / uuid4().hex
    batch.mkdir(parents=True)
    cases = {uuid4().hex: [early, changed] for early, changed in
             [(False, False), (False, True), (True, True), (True, False)]}
    save(batch, "manifest", dict(model=blind.live.MODEL, cases=cases))
    print(batch, flush=True)
    codes = {}
    for name in cases:
        with (batch / (name + ".log")).open("xb") as log:
            codes[name] = subprocess.run(
                [sys.executable, "-X", "utf8", script, name], cwd=batch,
                input=key.encode(), stdout=log, stderr=subprocess.STDOUT).returncode
        print(name, codes[name], flush=True)
    save(batch, "exit", codes)
    return int(any(codes.values()))


def child(quote_type):
    logging.disable(logging.CRITICAL)
    name, = sys.argv[1:]
    require(len(name) == 32 and bytes.fromhex(name).hex() == name, "bad case")
    case = quote_type(*metrics.read(Path("manifest.json"))["cases"][name])
    return int(not run(Path.cwd() / name, case, sys.stdin.buffer.read().decode()))


if __name__ == "__main__":
    sys.exit(main() if len(sys.argv) == 1 else child(Quote))
