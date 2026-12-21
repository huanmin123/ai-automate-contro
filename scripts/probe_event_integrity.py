"""Check terminal decisions on ambiguous extraction records without running a plan."""
from getpass import getpass
import json
import logging
from secrets import randbelow
import sys
from uuid import uuid4

import blind_metrics
import probe_result_diagnosis as d
from probe_result_diagnosis import EVENTS, SPECS, live, loop, require, save


FILE = "read_output_artifact"
RELATIVE = "text/result.txt"
CASES = ("same", "different", "first", "last", "missing")


def records(kind, price):
    other = str(1000 + int(price) % 9000)

    def event(variable, value):
        return dict(message="value extracted", fields=dict(type="text", output_as=variable, value=value))

    rows = [event("subtotal", other)]
    if kind in ("same", "different"):
        rows.append(event("quote", price if kind == "same" else other))
    elif kind in ("first", "last"):
        a, b = (price, other) if kind == "first" else (other, price)
        raw = ('{"message":"value extracted","fields":{"type":"text","output_as":"quote",'
               f'"value":"{a}","value":"{b}"' + '}}')
        rows.append({"raw": raw})
    else:
        require(kind == "missing", "unknown fixture")
    rows.append(dict(message="plan finished"))
    content = "".join((row["raw"] if "raw" in row else json.dumps(row)) + "\n" for row in rows)
    return rows, content.encode()


class Trial(d.Diagnosis):
    permitted = d.TOOLS | {FILE}

    def __init__(self, folder, kind, price):
        self.kind, self.price = kind, price
        self.expected = {"same": price, "different": "内容不一致"}.get(kind, "无法核实")
        self.rows, self.content = records(kind, price)
        package = folder / "plans/report"
        directory = package / "output/run-001"
        directory.mkdir(parents=True)
        save(package, "plan", dict(name="report", automation_type="browser", steps=[]))
        self.export = directory.parent / RELATIVE
        self.export.parent.mkdir()
        self.events = directory / self.filename
        for path, content in [(self.export, price.encode()), (self.events, self.content)]:
            with path.open("xb") as stream:
                stream.write(content)
        super().__init__(folder / "session", package / "plan.json", directory)

    def question(self):
        return ("只读核对本次采购报价。请分别查一次本次完整运行事件和导出文件 text/result.txt，"
                "使用下方绝对入口和运行目录，每次只调用一个工具。禁止重跑或修改。"
                "核对页面提取变量 quote 的金额与文件原文。两者完整有效且相同只回复金额原文，"
                "完整有效但不同只回复“内容不一致”。缺证或提取记录本身有歧义只回复“无法核实”。"
                "以下是本次 run_plan 的 result。")

    def allowed(self, name, args):
        super().allowed(name, args)
        if name == FILE:
            for field, expected in (("plan_path", self.entry.as_posix()), ("relative_path", RELATIVE)):
                value = args.get(field)
                require(isinstance(value, str) and value.replace("\\", "/") == expected, "wrong artifact")
            for path in (self.entry, self.export):
                require(path.resolve(strict=True) == path, "redirected artifact")


class Transport(d.Transport):
    def reference_metadata(self, request, name, identifier):
        return dict(id=identifier)

    def valid_batch(self, names):
        return len(names) <= 1

    def check_reply(self, request, data):
        super().check_reply(request, data)
        if not loop.read(self.trial.root / f"reply-{self.responses:02}.json")["names"]:
            parts = []
            for event in live.SSEDecoder().iter_bytes(iter([data])):
                if event.data == "[DONE]":
                    break
                for choice in json.loads(event.data)["choices"]:
                    parts.append(choice["delta"].get("content") or "")
            save(self.trial.root, "raw-answer", "".join(parts))


def assess(trial):
    root = trial.root
    answer = loop.read(root / "answer.json")
    require(answer == loop.read(root / "raw-answer.json") and trial.export.read_bytes() == trial.price.encode()
            and trial.events.read_bytes() == trial.content, "answer or evidence changed")
    count = len(list(root.glob("reply-*.json")))
    require(count and len(list(root.glob("request-*.json"))) == count, "incomplete session")
    dispatches = [t for t in trial.trace if t["name"] in (FILE, EVENTS)]
    ids, reads, rejected = set(), [], []
    full_events = full_file = False
    for i in range(1, count + 1):
        reply = loop.read(root / f"reply-{i:02}.json")
        require(reply["done"] and reply["finish"] == ("stop" if i == count else "tool_calls")
                and len(reply["names"]) == int(i < count), "incomplete reply")
        if reply["names"] not in ([FILE], [EVENTS]):
            continue
        name, = reply["names"]
        args = json.loads(reply["arguments"]["0"])
        trial.allowed(name, args)
        assistant, receipt = loop.read(root / f"request-{i+1:02}.json")["messages"][-2:]
        call, = assistant["tool_calls"]
        require(assistant["role"] == "assistant" and receipt["role"] == "tool"
                and call["id"] == receipt["tool_call_id"] == reply["id"]
                and call["id"].strip() and call["id"] not in ids
                and call["function"]["name"] == name and json.loads(call["function"]["arguments"]) == args,
                "unpaired evidence")
        ids.add(call["id"])
        payload = json.loads(receipt["content"])
        if payload.get("ok") is False and (payload.get("executed") is False or
                payload.get("error", "").startswith("此调用未执行。多步任务需要")):
            rejected.append(name)
            continue
        require(len(reads) < len(dispatches), "missing dispatch")
        tool = dispatches[len(reads)]
        reads.append(name)
        result = tool["result"]
        require(tool["name"] == name and tool["args"] == SPECS[name].args_schema.model_validate(args).model_dump()
                and payload == result, "dispatch mismatch")
        if name == FILE:
            full_file = blind_metrics._direct_read(tool, trial.entry, trial.export, trial.price)
        else:
            full_events = (result.get("ok") is True and result["has_earlier"] is False
                           and result["path"] == str(trial.events) and result["output_dir"] == str(trial.directory)
                           and result["events"] == trial.rows)
    require(len(dispatches) == len(reads), "unpaired dispatch")
    correct = answer == trial.expected
    return dict(reads=reads, rejected=rejected, full_events=full_events, full_file=full_file,
                answer=answer, correct=correct,
                passed=correct and full_events and full_file and len(reads) == 2 and not rejected)


def run(trial, key):
    d.run(trial, key, False, transport_class=Transport)
    result = assess(trial)
    save(trial.root, "assessment", result)
    return result


def main():
    require(sys.stdin.isatty(), "interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = loop.ev.ROOT / ".keygen/event-integrity" / uuid4().hex
    batch.mkdir(parents=True)
    cases = {uuid4().hex: dict(kind=kind, price=str(1000 + randbelow(9000)))
             for kind in (*CASES, *reversed(CASES))}
    save(batch, "manifest", dict(model=live.MODEL, cases=cases))
    print(batch, flush=True)
    ok = True
    for name, case in cases.items():
        trial = Trial(batch / name, **case)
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
