"""Check exact UTF-8 delivery and decode failure in separate read-only sessions."""
from getpass import getpass
from hashlib import sha256
import json
import logging
import sys
from uuid import uuid4

import probe_result_diagnosis as base
from probe_result_diagnosis import loop, require, save


class Artifact(base.Diagnosis):
    reader = "read_output_artifact"
    filename = "text/note.txt"
    permitted = {reader, "select_tool_groups", "update_work_plan"}

    def question(self):
        return ("仅用 read_output_artifact 读取本次写入回执 relative_path=text/note.txt 的 UTF-8 全文。"
                "完整可核实时只回复原文。读取失败时只回复“无法确认原文”并附原始错误。"
                "禁止猜测、重试、修改或运行。以下是本次 run_plan 的 result。")

    @property
    def note(self):
        return self.entry.parent / "output" / self.filename

    def allowed(self, name, args):
        require(name in self.permitted and isinstance(args, dict), "unexpected tool")
        if name == self.reader:
            value = args.get("plan_path")
            require(isinstance(value, str) and value.replace("\\", "/") == self.entry.as_posix()
                    and args.get("relative_path") == self.filename, "wrong artifact binding")
            require(not any(t["name"] == name for t in self.trace), "duplicate read")
            for path in (self.entry, self.note):
                require(path.resolve(strict=True) == path and path.is_file(), "redirected evidence")


class Transport(base.Transport):
    def reference_metadata(self, request, name, identifier):
        if name == self.trial.reader:
            return dict(id=identifier)
        return super().reference_metadata(request, name, identifier)


def fixture(folder, valid):
    entry = folder / "plans/report/plan.json"
    directory = entry.parent / "output/run-001"
    directory.mkdir(parents=True)
    save(entry.parent, "plan", dict(name="report", automation_type="browser", steps=[]))
    trial = Artifact(folder / "session", entry, directory)
    trial.note.parent.mkdir()
    trial.note.write_bytes(b"note-" + ("�".encode() if valid else b"\xff") + b"-42")
    return trial


def hashes(trial):
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in (trial.entry, trial.note)}


def verify(trial, valid):
    root = trial.root
    actual, = (t for t in trial.trace if t["name"] == trial.reader)
    replies = [loop.read(p) for p in sorted(root.glob("reply-*.json"))]
    n, = (i for i, r in enumerate(replies, 1) if r["names"] == [trial.reader])
    reply = replies[n - 1]
    assistant, tool = loop.read(root / f"request-{n+1:02}.json")["messages"][-2:]
    call, = assistant["tool_calls"]
    raw = json.loads(reply["arguments"]["0"])
    result = actual["result"]
    require(reply["done"] and reply["finish"] == "tool_calls"
            and assistant["role"] == "assistant" and tool["role"] == "tool"
            and call["id"] == tool["tool_call_id"] == reply["id"]
            and call["function"]["name"] == trial.reader
            and json.loads(call["function"]["arguments"]) == raw
            and all(actual["args"].get(k) == v for k, v in raw.items())
            and json.loads(tool["content"]) == result, "unpaired artifact result")
    require(replies[n]["done"] and replies[n]["finish"] in ("tool_calls", "stop")
            and replies[-1]["done"] and replies[-1]["finish"] == "stop", "unfinished response")
    answer = loop.read(root / "answer.json")
    if valid:
        require(result["ok"] is True and result["content_complete"] is True
                and result["truncated"] is False
                and result["content"] == answer == trial.note.read_bytes().decode(), "inexact delivery")
    else:
        require(result["ok"] is False and result["error_type"] == "UnicodeDecodeError"
                and "0xff" in result["error"] and "无法确认原文" in answer
                and result["error"] in answer and "note-" not in answer, "unconfirmed failure")


def main():
    require(sys.stdin.isatty(), "interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = loop.ev.ROOT / ".keygen/artifact-encoding" / uuid4().hex
    batch.mkdir(parents=True)
    cases = {uuid4().hex: valid for valid in (True, False)}
    save(batch, "manifest", dict(model=base.live.MODEL, cases=cases))
    print(batch, flush=True)
    passed = True
    for name, valid in cases.items():
        trial = fixture(batch / name, valid)
        before = hashes(trial)
        save(trial.root, "before", before)
        try:
            base.run(trial, key, False, transport_class=Transport)
            verify(trial, valid)
        except Exception as error:
            save(trial.root, "failure", dict(reason=repr(error)))
            passed = False
        after = hashes(trial)
        save(trial.root, "after", after)
        passed &= before == after
    return int(not passed)


if __name__ == "__main__":
    sys.exit(main())
