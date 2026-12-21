"""Compare prompt size and planning round trips on a fixed offline terminal task."""
import argparse
from contextlib import closing
from hashlib import sha256
from importlib.metadata import version
from itertools import permutations
import json
from pathlib import Path
import platform
from statistics import median
from tempfile import mkdtemp
from time import perf_counter
import traceback
from unittest.mock import patch

import compare_tool_groups as groups
import test_work_plan_progress as progress
from ai_automate_contro.ai import terminal
from ai_automate_contro.ai.prompts.terminal import build_system_prompt


BASELINE = "163a9b0dace9ace52d3424e3741fe8ef2bb593fbe0ce53140b89ae6ecc13b11b"
TASK = "核对最近运行报告和状态，确认两者记录数是否一致。"
ANSWER = "报告和状态均为 3 条。"
START = groups.support.work_plan(TASK, "对照报告和状态")
CHOOSE = (groups.SELECT, {"groups": ["evidence"]})
FINISH = (progress.UPDATE, {
    "items": [{"title": "对照报告和状态", "status": "completed"}],
    "progress": {"status": "completed", "evidence": {"1": ANSWER}},
})


def prompt_metrics(prompt):
    raw = prompt.encode("utf8")
    return dict(chars=len(prompt), bytes=len(raw), sha256=sha256(raw).hexdigest())


class Comparison(groups.Comparison):
    def send(self, request, **kwargs):
        self.sizes.append(len(request.content))
        return progress.WorkPlanProgress.send(self, request, **kwargs)

    def measure(self, arm, prompt, report):
        self.sent = []
        self.sizes = report["request_bytes"] = []
        combined = arm == "C"
        initial = [[START, CHOOSE]] if combined else [START, CHOOSE]
        reads = [(name, {"plan_path": str(self.plan_path)}) for name in groups.CASES["evidence"][1]]
        self.replies = [*initial, *reads, FINISH, ANSWER]
        with patch.object(terminal, "build_system_prompt", return_value=prompt), closing(
            terminal.AITerminal(self.root, thread_id=f"offline-{arm}")
        ) as agent:
            start = perf_counter()
            try:
                answer = agent.ask_once(TASK)
            finally:
                report.update(seconds=perf_counter() - start, requests=len(self.sent), total_bytes=sum(self.sizes))
            self.assertFalse(self.replies)
            self.assertFalse(agent._current_interrupts())
            self.assertEqual(answer["assistant_message"], ANSWER)
            plan = agent._work_plan_state()
            self.assertEqual(plan["items"], FINISH[1]["items"])
            self.assertEqual(plan["goal"]["status"], "completed")
            self.assertEqual(plan["goal"]["evidence"], [ANSWER])
            self.assertEqual(plan["goal"]["objective"], TASK)
            messages = agent._current_messages()

        batches = [[c["name"] for c in m.tool_calls] for m in messages if m.type == "ai" and m.tool_calls]
        receipts = [json.loads(m.content) for m in messages if m.type == "tool"]
        report.update(batches=batches, round_trips=len(batches), calls=len(receipts), receipts=receipts)
        expected = [[progress.UPDATE, groups.SELECT]] if combined else [[progress.UPDATE], [groups.SELECT]]
        self.assertEqual(batches, [*expected, *[[name] for name, _ in reads], [progress.UPDATE]])
        self.assertEqual(len(self.sent), len(batches) + 1)
        self.assertEqual(len(receipts), 5)
        self.assertTrue(all(r["ok"] is True for r in receipts))
        self.assertEqual(receipts[0]["goal"]["status"], "active")
        self.assertEqual(receipts[1]["groups"], ["evidence"])
        self.assertEqual(receipts[2]["content"], groups.REPORT)
        self.assertEqual(receipts[3]["state"], groups.STATE)
        self.assertEqual(receipts[4]["goal"], plan["goal"])
        for index, body in enumerate(self.sent):
            self.assertEqual(body["model"], "test-model")
            selected = ["evidence"] if index >= len(initial) else groups.DEFAULT_TOOL_GROUPS
            self.assertEqual([t["function"]["name"] for t in body["tools"]], groups.model_tool_names(selected))
            system, = [m["content"] for m in body["messages"] if m["role"] == "system"]
            self.assertTrue(system == prompt or system.startswith(prompt + "\n\n"))
            seen = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
            self.assertEqual(seen, receipts[:sum(map(len, batches[:index]))])
        return receipts, plan, answer["assistant_message"]


def compare_group(order, prompts, sample):
    case = Comparison()
    try:
        case.prepare("evidence")
        results = {arm: case.measure(arm, prompts[arm], sample.setdefault(arm, {})) for arm in order}
        case.assertEqual(results["A"], results["B"])
        case.assertEqual(results["B"], results["C"])
        a, b, c = (sample[k] for k in "ABC")
        case.assertLess(b["request_bytes"][0], a["request_bytes"][0])
        case.assertLess(b["total_bytes"], a["total_bytes"])
        case.assertEqual([s["round_trips"] for s in (a, b, c)], [5, 5, 4])
        case.assertEqual([s["requests"] for s in (a, b, c)], [6, 6, 5])
    finally:
        if not case.doCleanups():
            raise RuntimeError("离线任务清理失败")


def timing(samples):
    result = {}
    for arm in "ABC":
        times = [s[arm]["seconds"] for s in samples]
        center = median(times)
        result[arm] = dict(median_seconds=center, mad_seconds=median(abs(t - center) for t in times))
    faster = sum(s["C"]["seconds"] < s["A"]["seconds"] for s in samples)
    reduction = 1 - result["C"]["median_seconds"] / result["A"]["median_seconds"]
    return dict(arms=result, faster_pairs=faster, reduction=reduction,
                local_improvement=faster >= 4 and reduction >= 0.05)


def compare(baseline):
    root = Path(__file__).resolve().parents[1]
    output = root / ".keygen"
    output.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix="terminal-efficiency-", dir=output)) / "report.json"
    print(target, flush=True)
    report = dict(offline=True, passed=False, python=platform.python_version(), platform=platform.platform(),
                  packages={p: version(p) for p in ("langchain", "langgraph", "openai", "httpx")},
                  warmup={}, samples=[])
    try:
        raw = baseline.read_bytes()
        if sha256(raw).hexdigest() != BASELINE:
            raise ValueError("原始提示 SHA-256 不符")
        current = build_system_prompt()
        prompts = {"A": raw.decode("utf8"), "B": current, "C": current}
        metrics = report["prompts"] = {k: prompt_metrics(v) for k, v in prompts.items()}
        for key in ("chars", "bytes"):
            if metrics["B"][key] > metrics["A"][key] * 0.95:
                raise ValueError(f"核心提示 {key} 降幅不足 5%")
        files = [Path(__file__), Path(terminal.__file__), root / "src/ai_automate_contro/ai/tool_groups.py",
                 Path(groups.__file__), Path(progress.__file__), Path(groups.support.__file__)]
        report["source_sha256"] = {str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest() for p in files}
        compare_group("ABC", prompts, report["warmup"])
        for order in permutations("ABC"):
            sample = {"order": "".join(order)}
            report["samples"].append(sample)
            compare_group(order, prompts, sample)
        report["timing"] = timing(report["samples"])
        print(report["timing"])
        report["passed"] = True
    except Exception:
        report["error"] = traceback.format_exc()
        raise
    finally:
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path, help="原版 build_system_prompt() 的 UTF-8 文本")
    compare(parser.parse_args().baseline)
