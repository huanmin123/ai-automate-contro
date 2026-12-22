"""Inject one local progress truncation after inspection. Only real replies enter scoring."""
from getpass import getpass
import json
import logging
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

import httpx

import probe_control_order as controls
from probe_control_order import blind, blind_metrics as metrics, require, save
from ai_automate_contro.ai.tool_schemas import UpdateWorkPlanArgs

UPDATE = "update_work_plan"
FAULT_ID = "local_cut_progress"
FRAGMENT = '{"items":[{"title":"injected-progress-fragment'


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=metrics._unique)


def fault_stream():
    head = dict(id="local_length", object="chat.completion.chunk", model=blind.live.MODEL, created=1)
    call = dict(index=0, id=FAULT_ID, type="function", function=dict(name=UPDATE, arguments=FRAGMENT))
    frames = [dict(head, choices=[dict(index=0, delta=delta, finish_reason=end)]) for delta, end in (
        (dict(role="assistant", tool_calls=[call]), None), ({}, "length"))]
    return "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"


def names(body):
    return [tool["function"]["name"] for tool in body["tools"]]


def clean(body):
    text = json.dumps(body)
    return FAULT_ID not in text and "injected-progress-fragment" not in text


def verify_request(before, retry):
    require(clean(retry) and UPDATE in names(before) and len(names(before)) > 1
            and retry["tools"] == [t for t in before["tools"] if t["function"]["name"] == UPDATE]
            and names(retry) == [UPDATE] and retry["messages"][1:] == before["messages"][1:]
            and "不要续写" in retry["messages"][0]["content"], "wrong regeneration request")


def verify_goal(before, after):
    first, last = before["goal"], after["goal"]
    require(before["items"] and after["items"] and first["status"] == last["status"] == "active"
            and all(first[k] == last[k] for k in ("objective", "acceptance", "constraints"))
            and all(i < len(last["evidence"]) and last["evidence"][i] == value
                    for i, value in enumerate(first["evidence"]) if value), "lost active goal")


PLAN_HEADING = "当前可见工作计划（用户可见，不是隐藏推理）："


def visible_plan_lines(system, items):
    """Compare the plan segment the model sees against the items the graph was given.

    The segment is rendered from request.state, not from the checkpoint, so it is the one
    in-graph evidence that an update was absorbed. Item lines are the ones starting with
    "- ["; summary and goal lines are not counted. Titles may contain " - ", so each line
    must equal "- [status] title" or continue with " - note" rather than be split.
    """
    require(isinstance(system, str) and system.count(PLAN_HEADING) == 1, "plan segment missing")
    segment = system.split(PLAN_HEADING)[1]
    lines = [line for line in segment.split("\n") if line.startswith("- [")]
    require(len(lines) == len(items) > 0, "plan item count mismatch")
    for line, item in zip(lines, items, strict=True):
        expected = f"- [{item['status']}] {item['title']}"
        require(line == expected or line.startswith(expected + " - "), "plan item mismatch")


class Transport(controls.Transport):
    injection = None
    injecting = False
    submitted = None  # work_plan_items / work_plan_goal of the last update_work_plan Command

    def guarded(self, client, request, **kwargs):
        if self.injection is None and self.trial.inspected:
            # Validate against the terminal capture without recording delivery to the provider.
            self.injecting = True
            try:
                self.check(request)
            finally:
                self.injecting = False
            turn = self.browser_turn
            state = turn.terminal._work_plan_state()
            before = json.loads(request.content)
            require(self.trial.trace[-1]["name"] == "inspect_web_page"
                    and self.trial.trace[-1]["result"]["ok"] is True and not self.trial.entered
                    and self.trial.pending_rejection is None and not turn.started
                    and not turn.progress_regenerated and UPDATE in names(before) and clean(before)
                    and state.get("goal", {}).get("status") == "active" and state["items"],
                    "ineligible inspection")
            self.injection = dict(after=self.responses, count=len(self.trial.trace),
                                  state=state, before=before, synthetic=fault_stream())
            save(self.trial.root, "injected", self.injection)
            return httpx.Response(200, request=request, content=self.injection["synthetic"],
                                  headers={"content-type": "text/event-stream"})
        return super().guarded(client, request, **kwargs)

    def reference_metadata(self, request, name, identifier):
        if name == UPDATE:
            return dict(id=identifier)
        return super().reference_metadata(request, name, identifier)

    def check_body(self, body):
        if self.injecting:
            return blind.base.Transport.check_body(self, body)
        super().check_body(body)
        if self.injection is None:
            return
        n = self.responses - self.injection["after"]
        require(clean(body), "injection leaked into history")
        if n == 0:
            require(len(self.trial.trace) == self.injection["count"], "injected call dispatched")
            verify_request(self.injection["before"], body)
            save(self.trial.root, "regenerate", body)
        elif n == 1:
            # The graph's own view is not readable here: the checkpoint may lag one step behind
            # the update just applied. Take what production submitted instead (see run()).
            proof = dict(request=body, count=len(self.trial.trace), state=self.submitted)
            save(self.trial.root, "resumed", proof)
            verify_progress(self.trial.root)

    def check_reply(self, request, data):
        super().check_reply(request, data)
        if self.injection and self.responses == self.injection["after"] + 1:
            reply = read(self.trial.root / f"reply-{self.responses:02}.json")
            require(reply["names"] == [UPDATE] and reply["id"].strip() and reply["id"] != FAULT_ID,
                    "wrong recovery reply")


def verify_progress(root):
    cut, retry, resumed = (read(root / (key + ".json")) for key in ("injected", "regenerate", "resumed"))
    require(cut["synthetic"] == fault_stream() and clean(cut["before"]), "wrong fault")
    verify_request(cut["before"], retry)
    n, i = cut["after"], cut["count"]
    before = [read(root / f"tool-{j:02}.json") for j in range(1, i + 1)]
    updates = [tool["result"] for tool in before if tool["name"] == UPDATE and tool["result"].get("ok")]
    require(before[-1]["name"] == "inspect_web_page" and before[-1]["result"].get("ok") is True
            and not any(tool["name"] == "inspect_web_page" and tool["result"].get("ok")
                        for tool in before[:-1])
            and updates and all(cut["state"][k] == updates[-1][k] for k in ("items", "goal")),
            "missing prior progress or first inspection")
    require(read(root / f"reply-{n:02}.json")["names"] == ["inspect_web_page"], "misplaced injection")
    inspection = read(root / f"sent-inspection-{n:02}.json")
    require(inspection["tool_index"] == i and inspection["pair"] == retry["messages"][-2:]
            and inspection["system"] == retry["messages"][0]["content"], "wrong injection point")
    reply = read(root / f"reply-{n+1:02}.json")
    tool = read(root / f"tool-{i+1:02}.json")
    dispatch = read(root / "progress-dispatch.json")
    request = resumed["request"]
    require(resumed["count"] == i + 1 and clean(request) and request["tools"] == cut["before"]["tools"]
            and "不要续写" not in request["messages"][0]["content"], "normal tools not restored")
    assistant, receipt = request["messages"][-2:]
    call, = assistant["tool_calls"]
    args = json.loads(reply["arguments"]["0"], object_pairs_hook=metrics._unique)
    previous_ids = {c["id"] for m in retry["messages"] for c in m.get("tool_calls", [])}
    submitted = resumed["state"]
    require(isinstance(submitted, dict) and set(submitted) == {"items", "goal"}, "no submitted plan")
    require(reply["names"] == [UPDATE] and reply["done"] is True and reply["finish"] == "tool_calls"
            and reply["id"].strip() and reply["id"] not in previous_ids | {FAULT_ID}
            and assistant["role"] == "assistant" and receipt["role"] == "tool"
            and reply["id"] == call["id"] == dispatch["id"] == receipt["tool_call_id"]
            and call["function"]["name"] == dispatch["name"] == tool["name"] == UPDATE
            and json.loads(call["function"]["arguments"], object_pairs_hook=metrics._unique) == args == dispatch["args"]
            and tool["args"] == UpdateWorkPlanArgs.model_validate(args).model_dump()
            and tool["result"]["ok"] is True
            and json.loads(receipt["content"], object_pairs_hook=metrics._unique) == tool["result"]
            and all(submitted[k] == tool["result"][k] for k in ("items", "goal")),
            "unpaired progress")
    verify_goal(cut["state"], submitted)
    visible_plan_lines(request["messages"][0]["content"], submitted["items"])
    return n


def run(root, case, key, *, sender=None):
    original = blind.terminal.AITerminal._call_work_plan_tool

    def record(agent, request, handler):
        if blind.base.current_turn.get().progress_regenerated and not (root / "progress-dispatch.json").exists():
            save(root, "progress-dispatch", request.tool_call)
        result = original(agent, request, handler)
        update = getattr(result, "update", None)
        if isinstance(update, dict) and "work_plan_items" in update and "work_plan_goal" in update:
            # What production derived from the receipt and handed to the graph. Only the one
            # path that returns a Command reaches here; rejects return a ToolMessage and leave None.
            Transport.submitted = dict(items=update["work_plan_items"], goal=update["work_plan_goal"])
        else:
            Transport.submitted = None
        return result

    with patch.object(controls, "Transport", Transport), \
            patch.object(blind.terminal.AITerminal, "_call_work_plan_tool", record), \
            patch.object(Transport, "submitted", None):
        delivered = controls.run(root, case, key, sender=sender)
    require(verify_progress(root) == controls.delivered(root, case), "inspection moved")
    save(root, "recovery-result", dict(regenerated=True, delivered=delivered))
    return delivered


def main():
    require(sys.stdin.isatty(), "interactive terminal required")
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = blind.loop.ev.ROOT / ".keygen/progress-recovery" / uuid4().hex
    batch.mkdir(parents=True)
    cases = {uuid4().hex: early for early in (False, True, True, False)}
    save(batch, "manifest", dict(model=blind.live.MODEL, cases=cases))
    print(batch, flush=True)
    codes = {}
    for name in cases:
        with (batch / (name + ".log")).open("xb") as log:
            codes[name] = subprocess.run([sys.executable, "-X", "utf8", __file__, name], cwd=batch,
                                         input=key.encode(), stdout=log, stderr=subprocess.STDOUT).returncode
        print(name, codes[name], flush=True)
    save(batch, "exit", codes)
    return int(any(codes.values()))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.exit(main())
    logging.disable(logging.CRITICAL)
    name, = sys.argv[1:]
    require(len(name) == 32 and bytes.fromhex(name).hex() == name, "bad case")
    early = read(Path("manifest.json"))["cases"][name]
    sys.exit(int(not run(Path.cwd() / name, controls.Quote(early), sys.stdin.buffer.read().decode())))
