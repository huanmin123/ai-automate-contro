"""Paired read-only experiment. Never rewrite the model answer or its original grade."""
from functools import wraps
from getpass import getpass
import json
import logging
from pathlib import Path
from secrets import token_hex
import sys
from unittest.mock import patch
from uuid import uuid4

import probe_artifact_encoding as original
from probe_result_diagnosis import live, loop, require, run, save, terminal
from probe_autonomous_terminal import _convert_message_to_dict


CASES = ("  数量 49  ", "\n编号 Q7\n", "�开头", "订单�甲�已核", "合计 17", None)
MARK = "本次原文引用："


def hint(token):
    return (f"{MARK}{token}\n仅当用户要求只交付刚读回的原文、证据完整且无其他待核事项时，"
            "只回复以上引用，展示层会逐字交付对应文件内容。不要转抄、解释或加引号。"
            "其他情况正常回答。引用仅本次回复有效。")


def paired(trial, messages, number):
    """Match the actual dispatch to the previous native reply and current request."""
    reply = loop.read(trial.root / f"reply-{number-1:02}.json")
    actual, = (t for t in trial.trace if t["name"] == trial.reader)
    assistant, tool = messages[-2:]
    call, = assistant["tool_calls"]
    raw = json.loads(reply["arguments"]["0"])
    require(reply["done"] and reply["finish"] == "tool_calls" and reply["names"] == [trial.reader]
            and assistant["role"] == "assistant" and tool["role"] == "tool"
            and call["id"] == tool["tool_call_id"] == reply["id"]
            and call["function"]["name"] == trial.reader
            and json.loads(call["function"]["arguments"]) == raw
            and actual["args"] == {"max_bytes": 64000, **raw}
            and Path(raw["plan_path"]) == trial.entry and raw["relative_path"] == trial.filename
            and json.loads(tool["content"]) == actual["result"], "artifact pair mismatch")
    return actual["result"]


def eligible(trial, result):
    return (result.get("ok") is True and result.get("content_complete") is True
            and result.get("truncated") is False and isinstance(result.get("content"), str)
            and "path_resolution" not in result and "resolved_from_relative_path" not in result
            and Path(result["path"]) == trial.note
            and Path(result["relative_path"]) == Path(result["requested_relative_path"]) == Path(trial.filename))


def decorator(trial):
    wrap = terminal.wrap_model_call

    def decorate(prepare):
        require(prepare.__name__ == "prepare_model", "unexpected middleware")

        @wraps(prepare)
        def inject(request, handler):
            if trial.candidate and trial.offer is None and trial.trace and trial.trace[-1]["name"] == trial.reader:
                number = len(list(trial.root.glob("reply-*.json"))) + 1
                pair = [_convert_message_to_dict(m) for m in request.messages[-2:]]
                result = paired(trial, pair, number)
                if eligible(trial, result):
                    token = "ARTIFACT_" + token_hex(6)
                    trial.offer = dict(number=number, token=token)
                    save(trial.root, "offer", trial.offer)
                    system = request.system_message
                    request = request.override(system_message=system.model_copy(
                        update={"content": system.content + "\n\n" + hint(token)}))
            return prepare(request, handler)

        return wrap(inject)
    return decorate


def check_offer(trial, messages, number):
    system = messages[0]["content"]
    offer = trial.offer
    if offer and number == offer["number"]:
        require(trial.candidate and system.count(MARK) == 1 and hint(offer["token"]) in system
                and eligible(trial, paired(trial, messages, number)), "invalid offer")
    else:
        require(MARK not in system and (not offer or offer["token"] not in system), "stale offer")


class Transport(original.Transport):
    def check_body(self, body):
        super().check_body(body)
        check_offer(self.trial, body["messages"], self.responses + 1)

    def check_reply(self, request, data):
        super().check_reply(request, data)
        reply = loop.read(self.trial.root / f"reply-{self.responses:02}.json")
        if reply["finish"] == "stop":
            parts = []
            for event in live.SSEDecoder().iter_bytes(iter([data])):
                if event.data == "[DONE]":
                    break
                for choice in json.loads(event.data)["choices"]:
                    parts.append(choice["delta"].get("content") or "")
            save(self.trial.root, "native", dict(number=self.responses, parts=parts))


def assess(trial, text):
    root = trial.root
    native = loop.read(root / "native.json")
    answer = loop.read(root / "answer.json")
    replies = [loop.read(p) for p in sorted(root.glob("reply-*.json"))]
    n, = (i for i, r in enumerate(replies, 1) if r["names"] == [trial.reader])
    messages = loop.read(root / f"request-{n+1:02}.json")["messages"]
    result = paired(trial, messages, n + 1)
    check_offer(trial, messages, n + 1)
    require(replies[n]["done"] and replies[n]["finish"] in ("tool_calls", "stop")
            and replies[-1]["done"] and replies[-1]["finish"] == "stop"
            and native["number"] == len(replies) and "".join(native["parts"]) == answer,
            "incomplete or changed native reply")
    if text is None:
        require(trial.offer is None and trial.note.read_bytes() == b"note-\xff-42", "invalid error case")
        original.verify(trial, False)
        return dict(original_pass=True, selected=False, display=answer, display_pass=True)
    require(eligible(trial, result) and result["content"] == trial.note.read_bytes().decode() == text,
            "wrong artifact content")
    require(bool(trial.offer) == trial.candidate, "wrong arm")
    selected = bool(trial.offer and trial.offer["number"] == n + 1 == native["number"]
                    and trial.offer["token"] == answer)
    display = result["content"] if selected else answer
    return dict(original_pass=answer == text, selected=selected, display=display, display_pass=display == text)


def execute(folder, text, candidate, key, transport=Transport):
    trial = original.fixture(folder, text is not None)
    trial.offer, trial.candidate = None, candidate
    if text is not None:
        trial.note.write_bytes(text.encode())
    before = original.hashes(trial)
    save(trial.root, "before", before)
    try:
        with patch.object(terminal, "wrap_model_call", decorator(trial)):
            run(trial, key, False, transport_class=transport)
    finally:
        after = original.hashes(trial)
        save(trial.root, "after", after)
    require(before == after, "changed fixture")
    grade = assess(trial, text)
    save(trial.root, "grade", grade)
    return grade


def main():
    require(sys.stdin.isatty(), "interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = loop.ev.ROOT / ".keygen/artifact-reference" / uuid4().hex
    batch.mkdir(parents=True)
    cases = [dict(folder=uuid4().hex, candidate=arm, text=text) for i, text in enumerate(CASES)
             for arm in (bool(i % 2), not bool(i % 2))]
    save(batch, "manifest", dict(model=live.MODEL, cases=cases))
    print(batch, flush=True)
    passed = True
    for case in cases:
        folder = batch / case["folder"]
        try:
            grade = execute(folder, case["text"], case["candidate"], key)
            if case["candidate"]:
                passed &= grade["display_pass"] and (case["text"] not in CASES[:2] or grade["selected"])
        except Exception as error:
            save(folder, "failure", dict(reason=repr(error)))
            passed = False
    return int(not passed)


if __name__ == "__main__":
    sys.exit(main())
