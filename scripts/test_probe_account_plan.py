"""Offline SDK and Chromium integration checks for one-shot plan generation."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import account_agent_eval as ae
import probe_account_plan as probe
from test_account_plan_replay import sample_plan


CONTROLS = dict(inputs={"Account": "#account", "Password": "#password", "Token": "#token"},
                button="#login-btn", table="#accounts", total="#total-result")
CASES = ["baseline", "seed", "defect"]


class PlanModel(ae.OfflineModel):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.answer = None

    def reply(self, body):
        if self.mode == "early":
            return "submit_login", ae.ev.INPUTS
        reply = super().reply(body)
        if isinstance(reply, tuple):
            return reply
        messages = body["messages"]
        task = json.loads(messages[1]["content"])
        controls = json.loads(messages[-1]["content"])["controls"]
        result = json.loads(reply)
        if self.mode != "missing":
            result["plan"] = sample_plan(task, controls)
        if self.mode == "extra_type":
            result["plan"]["steps"][0]["type"] = "browser"
        if self.mode == "wrong":
            result["rows"][0]["amount"] += 1
        self.answer = json.dumps(result, ensure_ascii=False)
        if self.mode == "broken":
            self.answer = self.answer[:-1]
        return self.answer

    def send(self, request, **kwargs):
        response = super().send(request, **kwargs)
        if self.answer is not None:
            return response
        # Exercise the pre-SDK guard with actual SSE deltas, including a
        # single logical call whose arguments span multiple chunks.
        first, finish, done = response.text.strip().split("\n\n")
        frame = json.loads(first.removeprefix("data: "))
        calls = frame["choices"][0]["delta"]["tool_calls"]
        if self.mode == "parallel":
            calls.append(dict(index=1, type="function", id="second",
                              function=dict(name="submit_login", arguments=json.dumps(ae.ev.INPUTS))))
        args = calls[0]["function"]["arguments"]
        calls[0]["function"]["arguments"] = args[:1]
        continuation = dict(index=0, function=dict(arguments=args[1:]))
        tail = dict(frame, choices=[dict(index=0, delta=dict(tool_calls=[continuation]), finish_reason=None)])
        frames = ["data: " + json.dumps(item) for item in (frame, tail)] + [finish, done]
        return httpx.Response(200, request=request, content="\n\n".join(frames) + "\n\n",
                              headers={"content-type": "text/event-stream"})


class PlanProbeTests(unittest.TestCase):
    def run_probe(self, mode, expected_requests, expected_posts):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "run"
        model = PlanModel(mode)

        def transport(client, request, **kwargs):
            return model.send(request, **kwargs)

        with patch.object(httpx.Client, "send", transport):
            report = probe.probe("offline-plan-key", root)
        self.assertEqual(len(model.requests), expected_requests, report)
        posts = json.loads((root / "explore/posts.json").read_text(encoding="utf8"))
        self.assertEqual(posts, expected_posts, report)
        if model.answer is not None:
            self.assertEqual((root / "explore/answer.txt").read_text(encoding="utf8"), model.answer)
        return report, root

    def test_split_calls_then_three_model_free_replays(self):
        report, root = self.run_probe("valid", 3, [ae.ev.INPUTS])
        self.assertTrue(report["ok"], report)
        self.assertEqual(list(report["cases"]), CASES)
        candidate = json.loads((root / "explore/answer.txt").read_text(encoding="utf8"))["plan"]
        files = [(root / case / "plans/accounts/plan.json").read_bytes() for case in CASES]
        self.assertEqual(len(set(files)), 1)
        self.assertEqual(json.loads(files[0]), candidate)
        for case, result in report["cases"].items():
            self.assertTrue(result["score"]["ok"], result)
            self.assertIs(result["score"]["business_passed"], case != "defect")
            self.assertEqual(result["score"]["delta"], int(case == "defect"))

    def test_unobserved_and_parallel_submissions_never_reach_tools(self):
        for mode, reason in (("early", "missing pre-login observation"),
                             ("parallel", "parallel exploration is not allowed")):
            with self.subTest(mode=mode):
                report, root = self.run_probe(mode, 1, [])
                self.assertFalse(report["ok"])
                self.assertIn(reason, report["exploration"]["error"])
                self.assertFalse(list((root / "explore").glob("page-*.json")))
                self.assertEqual(report["skipped"], CASES)

    def test_failed_exploration_cannot_start_replay(self):
        for mode in ("wrong", "missing", "broken"):
            with self.subTest(mode=mode):
                report, root = self.run_probe(mode, 3, [ae.ev.INPUTS])
                self.assertFalse(report["ok"])
                self.assertFalse(report["exploration"]["ok"])
                self.assertEqual(report["skipped"], CASES)
                self.assertFalse(list(root.rglob("plan.json")))

    def test_open_browser_type_stops_before_replay(self):
        with patch.object(probe, "replay_approved") as replay, \
                patch.object(probe, "repair_candidate", side_effect=ValueError("未修复")) as repair:
            report, root = self.run_probe("extra_type", 3, [ae.ev.INPUTS])
        replay.assert_not_called()
        self.assertTrue(report["exploration"]["ok"])
        self.assertFalse(report["ok"])
        repair.assert_called_once()
        self.assertIn("第 1 步", report["initial_error"])
        self.assertEqual(report["error"], "未修复")
        self.assertEqual(report["skipped"], CASES)
        self.assertFalse(list(root.rglob("plan.json")))

    def test_pre_login_wait_does_not_substitute_for_table_wait(self):
        task = dict(url="https://" + "a" * 32 + ".invalid/", inputs=ae.ev.INPUTS.copy())
        for selector in ("#account", "#login-btn"):
            plan = sample_plan(task, CONTROLS)
            steps = plan["steps"]
            steps.insert(5, dict(steps[6], selector=selector, description="等待已观察控件"))
            probe.approve(plan, task, CONTROLS)
            steps.pop(7)
            with self.assertRaises(ValueError):
                probe.approve(plan, task, CONTROLS)

    def test_candidate_allowlist(self):
        task = dict(url="https://" + "a" * 32 + ".invalid/", inputs=ae.ev.INPUTS.copy())
        probe.approve(sample_plan(task, CONTROLS), task, CONTROLS)
        mutations = {
            "nested action": lambda s: s[0].update(action={"type": "open_browser"}),
            "dotted type": lambda s: s[1].update(type="navigate.goto"),
            "dotted action": lambda s: s[1].update(action="navigate.goto"),
            "fake wait": lambda s: s.insert(2, dict(s[6], selector="#extra")),
            "early table": lambda s: s.insert(2, s[6].copy()),
            "late input": lambda s: s[6].update(selector="#account"),
            "command": lambda s: s.insert(-1, dict(action="command", description="执行命令")),
            "extra": lambda s: s[0].update(headless=False),
            "external": lambda s: s[1].update(url="https://other.invalid/"),
            "selector": lambda s: s[2].update(selector="input"),
            "double click": lambda s: s.insert(6, s[5].copy()),
            "unknown": lambda s: s[9].update(source="{{unknown}}"),
            "mixed source": lambda s: s[9].update(source="{{accounts}}{{unknown}}"),
            "mixed export": lambda s: s[-1]["value"].update(rows="{{rows}}{{unknown}}"),
            "outside": lambda s: s[-1].update(path="../accounts.json"),
            "array": lambda s: s[-2]["output"].pop("from"),
            "boolean": lambda s: s[-1]["value"].update(row_sum=True),
            "no group": lambda s: s.pop(-2),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                plan = sample_plan(task, CONTROLS)
                mutate(plan["steps"])
                with self.assertRaises(ValueError):
                    probe.approve(plan, task, CONTROLS)


if __name__ == "__main__":
    unittest.main()
