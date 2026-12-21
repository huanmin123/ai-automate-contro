"""Paired, isolated search-mode experiment using real rg and the terminal graph."""
from dataclasses import replace
from getpass import getpass
import json
import logging
import sys
from threading import Lock
from unittest.mock import patch
from uuid import uuid4

from pydantic import Field, ValidationError

import probe_result_diagnosis as d
from probe_result_diagnosis import SPECS, live, loop, require, save
from ai_automate_contro.ai.tool_schemas import GrepProjectTextArgs


SEARCH = "grep_project_text"
FILE = "catalog.md"
MODE = "必须选择搜索模式。true 按固定原文匹配，false 使用正则表达式。"
CASES = (
    ("包含 shipped 或 failed 的行", ("shipped", "created", "failed", "pending")),
    ("以两个井号和一个空格开头的行", ("## first", "note ## other", "## last", "### nested")),
    ("含有完整原文 A|B 的行", ("A|B", "A", "tag A|B", "B")),
    ("含有完整原文 A.B 的行", ("A.B", "AxB", "tag A.B", "A0B")),
)


class ExplicitMode(GrepProjectTextArgs):
    literal: bool = Field(description=MODE)


def fixture(index):
    question, labels = CASES[index]
    codes = [uuid4().hex[:8] for _ in labels]
    require(len(set(codes)) == len(labels), "duplicate fixture codes")
    return dict(task=f"只读检索项目文件 {FILE}，仅搜索一次，找出所有{question}。"
                     "只回复这些行的行尾编号，按行序用英文逗号连接，不加空格。每次只调用一个工具。",
                lines=[f"{label} {code}" for label, code in zip(labels, codes)],
                answer=f"{codes[0]},{codes[2]}")


class Trial(d.Diagnosis):
    reader = SEARCH
    permitted = {SEARCH, "select_tool_groups", "update_work_plan"}

    def __init__(self, root, case, explicit):
        self.root, self.case, self.explicit = root, case, explicit
        root.mkdir()
        self.task = case["task"]
        self.entered, self.trace = [], []
        self.pending_rejection = None
        self.lock = Lock()
        self.path = root / FILE
        self.original = ("\n".join(case["lines"]) + "\n").encode()
        with self.path.open("xb") as stream:
            stream.write(self.original)
        save(root, "task", self.task)

    def allowed(self, name, args):
        require(name in self.permitted and isinstance(args, dict), "unexpected tool")
        if name == SEARCH:
            require(args.get("root_path") in (FILE, "./" + FILE)
                    and args.get("include_output", False) is False
                    and self.path.resolve(strict=True) == self.path and self.path.read_bytes() == self.original,
                    "outside search fixture")


class Transport(d.Transport):
    def reference_metadata(self, request, name, identifier):
        return dict(id=identifier)

    def valid_batch(self, names):
        return len(names) <= 1

    def check_body(self, body):
        super().check_body(body)
        spec, = (t["function"]["parameters"] for t in body["tools"] if t["function"]["name"] == SEARCH)
        field = spec["properties"]["literal"]
        require(("literal" in spec["required"]) == self.trial.explicit and field["type"] == "boolean"
                and (field["description"] == MODE and "default" not in field if self.trial.explicit
                     else field.get("default") is True and field["description"] == "按固定字符串搜索。"),
                "wrong search schema")

    def check_reply(self, request, data):
        super().check_reply(request, data)
        if not loop.read(self.trial.root / f"reply-{self.responses:02}.json")["names"]:
            fragments = []
            for event in live.SSEDecoder().iter_bytes(iter([data])):
                if event.data == "[DONE]":
                    break
                for choice in json.loads(event.data)["choices"]:
                    fragments.append(choice["delta"].get("content") or "")
            save(self.trial.root, "raw-answer", "".join(fragments))


def assess(trial):
    root = trial.root
    answer = loop.read(root / "answer.json")
    require(answer == loop.read(root / "raw-answer.json") and trial.path.read_bytes() == trial.original,
            "answer or fixture changed")
    schema = ExplicitMode if trial.explicit else GrepProjectTextArgs
    sent = [t for t in trial.trace if t["name"] == SEARCH]
    replies = sorted(root.glob("reply-*.json"))
    require(replies and len(replies) == len(list(root.glob("request-*.json"))), "incomplete session")
    modes, rows, seen = [], [], set()
    dispatched = misses = 0
    for i in range(1, len(replies) + 1):
        reply = loop.read(root / f"reply-{i:02}.json")
        require(reply["done"] and reply["finish"] == ("tool_calls" if i < len(replies) else "stop")
                and len(reply["names"]) == int(i < len(replies)), "incomplete reply")
        if reply["names"] != [SEARCH]:
            continue
        args = json.loads(reply["arguments"]["0"])
        modes.append(args.get("literal", "omitted"))
        messages = loop.read(root / f"request-{i+1:02}.json")["messages"]
        assistant, receipt = messages[-2:]
        call, = assistant["tool_calls"]
        require(assistant["role"] == "assistant" and receipt["role"] == "tool"
                and call["id"] == receipt["tool_call_id"] == reply["id"] and call["id"].strip()
                and call["id"] not in seen and call["function"]["name"] == SEARCH
                and json.loads(call["function"]["arguments"]) == args, "unpaired search")
        seen.add(call["id"])
        result = json.loads(receipt["content"])
        try:
            actual = schema.model_validate(args).model_dump()
        except ValidationError:
            require(result.get("executed") is False and result.get("error_type") == "invalid_arguments",
                    "missing argument rejection")
            continue
        tool = sent[dispatched]
        dispatched += 1
        require(tool["args"] == actual and tool["result"] == result, "dispatch mismatch")
        if result["ok"] is not True:
            continue
        require(result["root"] == str(trial.path) and result["literal"] is actual["literal"]
                and result["pattern"] == actual["pattern"], "wrong search result")
        matches = [r for r in result["matches"] if r["type"] == "match"]
        require(len(matches) == result["match_count"] and all(
            r["path"] == str(trial.path) and 1 <= r["line"] <= len(trial.case["lines"])
            and r["text"] == trial.case["lines"][r["line"] - 1] for r in matches), "unverified lines")
        misses += int(not matches)
        if not result["truncated"]:
            rows = [r["line"] for r in matches]
    require(dispatched == len(sent), "extra dispatch")
    correct = answer == trial.case["answer"]
    return dict(modes=modes, dispatched=dispatched, misses=misses, repeated=len(modes) > 1,
                correct=correct, passed=len(modes) == 1 and rows == [1, 3] and correct)


def run(trial, key):
    original = SPECS[SEARCH]
    spec = replace(original, args_schema=ExplicitMode) if trial.explicit else original
    with patch.dict(SPECS, {SEARCH: spec}):
        d.run(trial, key, False, transport_class=Transport)
    require(SPECS[SEARCH] is original, "search schema leak")
    result = assess(trial)
    save(trial.root, "assessment", result)
    return result


def main(*, make_case=fixture, directory="search-mode", trial_type=Trial):
    require(sys.stdin.isatty(), "interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = loop.ev.ROOT / ".keygen" / directory / uuid4().hex
    batch.mkdir(parents=True)
    manifest = {}
    for repeat in range(2):
        for index in range(len(CASES)):
            case = make_case(index)
            for explicit in (bool(repeat), not repeat):
                manifest[uuid4().hex] = dict(repeat=repeat, index=index, case=case, explicit=explicit)
    save(batch, "manifest", dict(model=live.MODEL, sessions=manifest, mode=MODE))
    print(batch, flush=True)
    ok = True
    for name, item in manifest.items():
        trial = trial_type(batch / name, item["case"], item["explicit"])
        try:
            result = run(trial, key)
            ok &= result["passed"]
            print(name, result["passed"], flush=True)
        except Exception as error:
            save(trial.root, "failure", dict(reason=repr(error)))
            print(name, type(error).__name__, flush=True)
            ok = False
    return int(not ok)


if __name__ == "__main__":
    sys.exit(main())
