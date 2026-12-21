"""Measure prompt layers with paired offline SSE turns and identical tool schemas."""
from contextlib import closing, nullcontext
from dataclasses import replace
import json
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
import traceback
from unittest.mock import create_autospec, patch

from compare_tool_groups import Comparison, SELECT
import test_terminal_requests as support
from ai_automate_contro.ai.prompts.terminal import (
    BROWSER_INSTRUCTIONS, DESKTOP_INSTRUCTIONS, build_system_prompt,
)
from ai_automate_contro.ai.terminal_tool_registry import (
    AI_TERMINAL_TOOL_SPECS as SPECS, DEFAULT_TOOL_GROUPS, model_tool_names,
)


DETAILS = {"browser": BROWSER_INSTRUCTIONS, "desktop": DESKTOP_INSTRUCTIONS}
BOTH = "\n\n".join(DETAILS.values())
PROBES = {
    "browser": ("探测网页。", "inspect_web_page", {"url": "https://offline.invalid"}),
    "desktop": ("探测桌面。", "inspect_desktop", {}),
}


class PromptComparison(Comparison):
    def prepare(self, scenario):
        super().prepare(scenario)
        self.probes = {}
        for line, (_, name, _) in PROBES.items():
            spec = SPECS[name]
            stub = create_autospec(spec.handler, return_value={"ok": True, "source": line})
            self.enterContext(patch.dict(SPECS, {name: replace(spec, handler=stub)}))
            self.probes[line] = stub

    def measure(self, scenario, layered, report):
        self.report = report
        report.update(tools=[], request_body_bytes=[], events=[])
        self.sent = []
        for stub in self.probes.values():
            stub.reset_mock()
        if scenario in PROBES:
            prompt, name, args = PROBES[scenario]
            calls = [(SELECT, {"groups": [scenario]}), (name, args)]
        else:
            prompt = "校验计划。"
            calls = [("validate_plan", {"plan_path": str(self.plan_path)})]
        self.replies = [*calls, "done"]

        def record(event):
            if event.kind in ("tool_started", "tool_finished"):
                report["events"].append(dict(kind=event.kind, **event.data))

        view = nullcontext() if layered else patch(
            "ai_automate_contro.ai.terminal_context.line_instructions", return_value=BOTH
        )
        # Issue the same sequence in each arm, retaining references in the full comparison.
        issued = 0

        def paired_token(size):
            nonlocal issued
            self.assertEqual(size, 4)
            issued += 1
            return issued.to_bytes(size, "big").hex()

        tokens = patch("ai_automate_contro.ai.plan_reference.token_hex", side_effect=paired_token)
        with view, tokens, closing(support.AITerminal(self.root, thread_id="offline")) as agent:
            start = perf_counter()
            try:
                answer = agent.ask_once(prompt, event_sink=record)
            finally:
                sizes = report["request_body_bytes"]
                report.update(seconds=perf_counter() - start, first_body_bytes=sizes[0] if sizes else None,
                              total_body_bytes=sum(sizes), requests=len(sizes))
            self.assertEqual(answer["assistant_message"], "done")
            self.assertFalse(self.replies)
            self.assertFalse(agent._current_interrupts())
            results = [json.loads(m.content) for m in agent._current_messages() if m.type == "tool"]

        count = len(calls) + 1
        self.assertEqual(len(self.sent), count)
        self.assertEqual(len(results), len(calls))
        for line, stub in self.probes.items():
            self.assertEqual(stub.call_count, int(scenario == line))
        if scenario in PROBES:
            self.assertEqual(results[0], dict(ok=True, groups=[scenario], tools=report["tools"][1]))
            self.assertEqual(results[1]["source"], scenario)
        else:
            self.assertEqual(results[0]["errors"], [])
        events = report["events"]
        self.assertEqual([(e["tool_name"], e["kind"]) for e in events],
                         [(name, kind) for name, _ in calls for kind in ("tool_started", "tool_finished")])
        self.assertTrue(all(e["ok"] for e in events[1::2]))
        for i, body in enumerate(self.sent):
            self.assertEqual(body["model"], "test-model")
            switched = scenario in PROBES and i > 0
            groups = [scenario] if switched else DEFAULT_TOOL_GROUPS
            self.assertEqual(report["tools"][i], model_tool_names(groups))
            messages = body["messages"]
            self.assertEqual([json.loads(m["content"]) for m in messages if m["role"] == "tool"], results[:i])
            system, = [m for m in messages if m["role"] == "system"]
            detail = (DETAILS[scenario] if switched else "") if layered else BOTH
            prefix = build_system_prompt() + ("\n\n" + detail if detail else "")
            content = system["content"]
            self.assertTrue(content.startswith(prefix))
            for block in DETAILS.values():
                self.assertEqual(content.count(block), int(block in detail))
            # Compare every remaining HTTP field, including the dynamic suffix.
            suffix = content[len(prefix):]
            self.assertTrue(not suffix or suffix.startswith("\n\n当前 AI 终端上下文："))
            system["content"] = suffix
        return self.sent, results, events


def compare():
    root = Path(__file__).resolve().parents[1] / ".keygen"
    root.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix="prompt-layers-", dir=root)) / "report.json"
    print(target, flush=True)
    report = dict(offline=True, model="test-model", manual_interventions=0,
                  false_positives=None, false_negatives=None, applicability="无异常检测任务", scenarios={})
    for scenario in ("default", *PROBES):
        batches = report["scenarios"][scenario] = {"pairs": []}
        pairs = batches["pairs"]
        for index in range(1, 4):
            case = PromptComparison()
            before, after = {}, {}
            pair = dict(index=index, passed=False, both=before, layered=after)
            pairs.append(pair)
            try:
                case.prepare(scenario)
                original = case.measure(scenario, False, before)
                # Preserve tool paths but isolate thread state between arms.
                (case.root / ".keygen").rename(case.root / "control-state")
                candidate = case.measure(scenario, True, after)
                case.assertEqual(original, candidate)
                for key in ("first_body_bytes", "total_body_bytes"):
                    case.assertLess(after[key], before[key])
                pair["passed"] = True
                print(scenario, index, before["request_body_bytes"], after["request_body_bytes"], flush=True)
            except Exception:
                pair["error"] = traceback.format_exc()
                print(pair["error"], flush=True)
            finally:
                case.doCleanups()
            batches.update(first_pass=pairs[0]["passed"],
                           consecutive_passes=len(pairs) == 3 and all(p["passed"] for p in pairs))
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return int(not all(s["consecutive_passes"] for s in report["scenarios"].values()))


if __name__ == "__main__":
    raise SystemExit(compare())
