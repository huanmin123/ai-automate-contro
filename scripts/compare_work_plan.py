"""Compare explicit and bound work-plan updates using offline SDK responses."""
import json
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
import traceback

import test_terminal_requests as support


TOOLS = ("validate_plan", "review_plan_quality", "run_plan")
REQUEST = "检查模型连通性"
PONG = {"ok": True, "message": "pong"}


def progress(path, automatic, active):
    items = []
    for i, title in enumerate(("校验计划", "质量复查", "运行计划", "人工验收")):
        status = "completed" if i < active else "in_progress" if i == active else "pending"
        item = dict(title=title, status=status)
        if automatic and i < len(TOOLS):
            item["complete_on"] = dict(tool=TOOLS[i], plan_path=path)
        items.append(item)
    return dict(summary=REQUEST, items=items)


class Comparison(support.TerminalRequests):
    def send(self, request, **kwargs):
        self.sizes.append(len(request.content))
        return super().send(request, **kwargs)

    def measure(self, automatic, report):
        self.sizes = report["request_body_bytes"] = []
        events = report["work_plan_events"] = []
        self.setUp()
        agent = self.terminal()
        path = str(self.plan_path.resolve())
        plans = [progress(path, automatic, i) for i in range(4)]
        goal = dict(objective=REQUEST, constraints=[], acceptance=["校验、复查和运行均通过"])
        active = dict(goal, status="active", blocker="", evidence=[])
        expected = [dict(plan, goal=active) for plan in plans]
        self.replies = [("update_work_plan", dict(plans[0], goal=goal))]
        for i, tool in enumerate(TOOLS, 1):
            args = dict(plan_path=path)
            if tool == "review_plan_quality":
                args["user_request"] = REQUEST
            self.replies.append((tool, args))
            if tool == "run_plan":
                self.replies.append(json.dumps(PONG))
            if not automatic:
                self.replies.append(("update_work_plan", plans[i]))
        self.replies.append("done")

        def record(event):
            if event.kind == "work_plan_updated":
                events.append(event.data)

        start = perf_counter()
        try:
            answer = agent.ask_once(REQUEST, event_sink=record)
        finally:
            report.update(seconds=perf_counter() - start, total_body_bytes=sum(self.sizes))

        report["tool_results"] = results = [
            json.loads(message["content"]) for message in self.sent[-1]["messages"] if message["role"] == "tool"
        ]
        self.assertEqual(answer["assistant_message"], "done")
        self.assertFalse(self.replies)
        self.assertEqual(events, expected)
        self.assertEqual(agent._work_plan_state(), expected[-1])
        self.assertEqual({body["model"] for body in self.sent}, {"test-model"})
        sources = ["main" if body.get("tools") else "controlled_ai" for body in self.sent]
        main = 5 if automatic else 8
        self.assertEqual(sources, ["main"] * (main - (1 if automatic else 2)) +
                         ["controlled_ai"] + ["main"] * (1 if automatic else 2))
        self.assertEqual(len(self.sizes), main + 1)
        self.assertEqual(len(results), main - 1)
        validation, review, run = results[1:4] if automatic else results[1::2]
        for result in (validation, review, run):
            self.assertIs(result["ok"], True)
        self.assertEqual(validation["errors"], [])
        self.assertIs(review["passed"], True)
        self.assertEqual(review["severity"], "pass")
        self.assertEqual(run["result"]["status"], "passed")
        self.assertTrue(Path(run["result"]["output_dir"]).is_dir())
        artifact = self.plan_path.parent / "output/ai/connectivity/result.json"
        parsed = json.loads(artifact.read_text(encoding="utf8"))["parsed"]
        report["business"] = dict(signature=review["plan_signature"], status=run["result"]["status"], parsed=parsed)
        self.assertEqual(parsed, PONG)


def compare():
    root = Path(__file__).resolve().parents[1] / ".keygen"
    root.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix="work-plan-", dir=root)) / "report.json"
    print(target, flush=True)
    pairs = []
    report = dict(offline=True, model="test-model", manual_interventions=0,
                  false_positives=None, false_negatives=None, applicability="仅成功路径，无异常检测样本", pairs=pairs)
    for i in range(3):
        pair = dict(index=i + 1, passed=False)
        pairs.append(pair)
        try:
            for mode in ("explicit", "automatic"):
                case = Comparison()
                pair[mode] = {}
                try:
                    case.measure(mode == "automatic", pair[mode])
                finally:
                    case.doCleanups()
            before, after = pair["explicit"], pair["automatic"]
            case.assertEqual(before["business"], after["business"])
            case.assertLess(after["total_body_bytes"], before["total_body_bytes"])
            pair["passed"] = True
            print(i + 1, before["total_body_bytes"], after["total_body_bytes"], flush=True)
        except Exception:
            pair["error"] = traceback.format_exc()
            print(pair["error"], flush=True)
        report.update(first_pass=pairs[0]["passed"], consecutive_passes=all(p["passed"] for p in pairs))
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return int(not report["consecutive_passes"])


if __name__ == "__main__":
    raise SystemExit(compare())
