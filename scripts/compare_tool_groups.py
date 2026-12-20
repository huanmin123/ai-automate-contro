"""Paired offline HTTP measurements with real graph dispatch and scripted SSE."""
from contextlib import closing, nullcontext
import json
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
import traceback
from unittest.mock import patch

import test_terminal_requests as support
from ai_automate_contro.ai.terminal_tool_registry import (
    AI_TERMINAL_TOOL_SPECS, DEFAULT_TOOL_GROUPS, model_tool_names,
)


SELECT = "select_tool_groups"
CASES = {
    "default": ("校验计划并读取计划包。", ["validate_plan", "read_plan_package"]),
    "evidence": ("读取最近运行报告和状态。", ["read_latest_run_report", "read_latest_run_state"]),
    "schedule": ("列出定时计划。", ["list_schedules"]),
}
REPORT = "# demo\n执行成功，记录 3 条。"
STATE = {"status": "success", "variables": {"count": 3}}


def original_tools(tools, state):
    return [tool for tool in tools if tool.name != SELECT]


class Comparison(support.TerminalRequests):
    def prepare(self, scenario):
        self.setUp()
        if scenario == "evidence":
            run = self.plan_path.parent / "output/seed"
            run.mkdir(parents=True)
            (run / "result.json").write_text('{"ok":true}', encoding="utf8")
            (run / "report.md").write_bytes(REPORT.encode("utf8"))
            (run / "state.json").write_text(json.dumps(STATE), encoding="utf8")

    def send(self, request, **kwargs):
        body = json.loads(request.content)
        names = [tool["function"]["name"] for tool in body["tools"]]
        self.report["tools"].append(names)
        self.report["request_body_bytes"].append(len(request.content))
        reply = self.replies[0]
        if isinstance(reply, tuple):
            self.assertIn(reply[0], names)
        return super().send(request, **kwargs)

    def measure(self, scenario, grouped, report):
        self.report = report
        report.update(tools=[], request_body_bytes=[], events=[])
        self.sent = []
        prompt, names = CASES[scenario]
        args = {} if scenario == "schedule" else {"plan_path": str(self.plan_path)}
        switch = grouped and scenario != "default"
        calls = [(SELECT, {"groups": [scenario]})] if switch else []
        if len(names) > 1:
            calls.append(support.work_plan(prompt, *names))
        calls.extend((name, args) for name in names)
        self.replies = [*calls, "done"]

        def record(event):
            if event.kind in ("tool_started", "tool_finished"):
                report["events"].append(dict(kind=event.kind, **event.data))

        view = nullcontext() if grouped else patch("ai_automate_contro.ai.terminal.model_tools_for_state", original_tools)
        with view, closing(support.AITerminal(self.root, thread_id="offline")) as agent:
            start = perf_counter()
            try:
                answer = agent.ask_once(prompt, event_sink=record)
            finally:
                sizes = report["request_body_bytes"]
                report.update(seconds=perf_counter() - start, first_body_bytes=sizes[0] if sizes else None,
                              total_body_bytes=sum(sizes))
            self.assertEqual(answer["assistant_message"], "done")
            self.assertFalse(self.replies)
            self.assertFalse(agent._current_interrupts())
            results = [json.loads(m.content) for m in agent._current_messages() if m.type == "tool"]

        count = len(calls) + 1
        self.assertEqual(len(self.sent), count)
        self.assertEqual({b["model"] for b in self.sent}, {"test-model"})
        events = report["events"]
        visible = [name for name, _ in calls if name != "update_work_plan"]
        self.assertEqual([(e["tool_name"], e["kind"]) for e in events],
                         [(name, kind) for name in visible for kind in ("tool_started", "tool_finished")])
        self.assertEqual([e["ok"] for e in events[1::2]], [True] * len(visible))
        self.assertEqual(len(results), len(calls))
        for i, body in enumerate(self.sent):
            if grouped:
                expected = model_tool_names([scenario] if switch and i else DEFAULT_TOOL_GROUPS)
                self.assertNotIn("run_schedule_now", report["tools"][i])
            else:
                expected = [name for name in AI_TERMINAL_TOOL_SPECS if name != SELECT]
                self.assertEqual(len(expected), 41)
            self.assertEqual(report["tools"][i], expected)
            self.assertEqual([json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"], results[:i])
        if switch:
            self.assertEqual(results.pop(0), dict(ok=True, groups=[scenario], tools=report["tools"][1]))
        if len(names) > 1:
            self.assertEqual(results.pop(0)["goal"]["objective"], prompt)
        if scenario == "default":
            self.assertEqual(results[0]["errors"], [])
            self.assertEqual(results[1]["summary"]["name"], "demo")
        elif scenario == "evidence":
            self.assertEqual(results[0]["content"], REPORT)
            self.assertEqual(results[1]["state"], STATE)
        else:
            self.assertEqual(results[0]["schedules"], [])
        systems = [[m for m in b["messages"] if m["role"] == "system"] for b in self.sent]
        # Events omit null fields, so compare graph results and events separately across arms.
        return results, events[2 * int(switch):], systems[0], systems[1 + int(switch):]


def compare():
    root = Path(__file__).resolve().parents[1] / ".keygen"
    root.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix="tool-groups-", dir=root)) / "report.json"
    print(target, flush=True)
    report = dict(offline=True, model="test-model", manual_interventions=0,
                  false_positives=None, false_negatives=None, applicability="无异常检测任务", scenarios={})
    for scenario in CASES:
        batches = report["scenarios"][scenario] = {"pairs": []}
        pairs = batches["pairs"]
        for index in range(1, 4):
            case = Comparison()
            before, after = {}, {}
            pair = dict(index=index, passed=False, original=before, grouped=after)
            pairs.append(pair)
            try:
                case.prepare(scenario)
                original = case.measure(scenario, False, before)
                # Isolate checkpoints while retaining absolute paths in tool results.
                (case.root / ".keygen").rename(case.root / "control-state")
                grouped = case.measure(scenario, True, after)
                case.assertEqual(original, grouped)
                for key in ("first_body_bytes", "total_body_bytes"):
                    case.assertLess(after[key], before[key])
                pair["passed"] = True
                print(scenario, index, before["request_body_bytes"], after["request_body_bytes"], flush=True)
            except Exception:
                pair["error"] = traceback.format_exc()
                print(pair["error"], flush=True)
            finally:
                case.doCleanups()
            batches.update(first_pass=pairs[0]["passed"], consecutive_passes=len(pairs) == 3 and all(p["passed"] for p in pairs))
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return int(not all(s["consecutive_passes"] for s in report["scenarios"].values()))


if __name__ == "__main__":
    raise SystemExit(compare())
