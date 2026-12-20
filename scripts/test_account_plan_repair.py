"""Offline correction requests and isolated Chromium replays for P0.2c."""
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import account_agent_eval as ae
import probe_account_agent as live
import probe_account_plan as probe
from test_account_plan_replay import sample_plan
from test_probe_account_plan import CASES, CONTROLS, PlanModel


KEY = "offline-correction-sentinel"


class RepairTests(unittest.TestCase):
    def setUp(self):
        task = dict(url="https://" + "ab" * 16 + ".invalid/", inputs=ae.ev.INPUTS.copy())
        self.valid = sample_plan(task, CONTROLS)
        self.proposed = dict(plan=deepcopy(self.valid), task=task, controls=deepcopy(CONTROLS))
        self.steps = self.proposed["plan"]["steps"]
        for step, name in zip(self.steps[2:5], ("account", "password", "token"), strict=True):
            step["value"] = "{{" + name + "}}"

    def finish(self, indices, *, explored=True, mode="valid", changes=None):
        original = deepcopy(self.proposed)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        model = ae.OfflineModel()
        if changes is None:
            changes = self.replacements(indices)
        answer = json.dumps(dict(replacements=changes))
        if mode == "tool":
            answer = ("read_page", {})
        elif mode == "echo":
            answer = KEY
        model.reply = lambda body: answer
        observed = []

        def send(client, request, **kwargs):
            observed.append((str(request.url), request.headers.get("Authorization"),
                             kwargs.get("follow_redirects"), [os.getenv(k) for k in live.TRACING]))
            response = model.send(request, **kwargs)
            if mode == "truncated":
                # The JSON itself is valid. Only the stream finish reason disallows it.
                return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                      content=response.content.replace(b'"stop"', b'"length"'))
            return response

        with patch.object(httpx.Client, "send", send):
            report = probe.finish_candidate(KEY, root, self.proposed, dict(ok=explored))
        self.assertEqual(original, self.proposed)
        self.assertEqual(json.loads((root / "report.json").read_text(encoding="utf8")), report)
        for file in root.rglob("*"):
            if file.is_file():
                self.assertNotIn(KEY.encode(), file.read_bytes(), str(file))
        self.assertEqual(len(model.requests), int(bool(indices)), report)
        if indices:
            self.assertEqual(observed, [(live.BASE + "/chat/completions", "Bearer " + KEY,
                                         False, ["false"] * len(live.TRACING))])
            body = model.requests[0]
            self.assertNotIn("tools", body)
            self.assertNotIn(KEY, json.dumps(body))
            self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
            payload = json.loads(body["messages"][1]["content"])
            self.assertEqual(set(payload), {"inputs", "controls", "issues"})
            self.assertEqual(payload["inputs"], ae.ev.INPUTS)
            self.assertEqual(payload["controls"], CONTROLS)
            for index, issue in zip(indices, payload["issues"], strict=True):
                self.assertEqual(set(issue), {"index", "step", "reason"})
                self.assertEqual(issue["index"], index)
                expected = self.steps[index - 1].copy()
                if expected["action"] == "fill" and expected["type"] == "element":
                    expected.update(action="element", type="fill")
                self.assertEqual(issue["step"], expected)
                self.assertTrue(issue["reason"])
        return report, root

    def replacements(self, indices):
        return [dict(index=i, step=deepcopy(self.valid["steps"][i - 1])) for i in indices]

    def test_fill_correction_replays_same_plan_three_times(self):
        report, root = self.finish([3, 4, 5])
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["corrected_steps"], [3, 4, 5])
        self.assertEqual(list(report["cases"]), CASES)
        for case, result in report["cases"].items():
            plan = root / case / "plans/accounts/plan.json"
            self.assertEqual(json.loads(plan.read_text(encoding="utf8")), self.valid)
            self.assertTrue(result["score"]["ok"], result)
            self.assertEqual(result["score"]["delta"], int(case == "defect"))
            self.assertIs(result["score"]["business_passed"], case != "defect")

    def test_fresh_exploration_automatically_corrects_before_replay(self):
        model = PlanModel("extra_type")
        correction = ae.OfflineModel()
        correction.reply = lambda body: json.dumps(dict(replacements=self.replacements([1])))

        def send(client, request, **kwargs):
            if "tools" in json.loads(request.content):
                return model.send(request, **kwargs)
            return correction.send(request, **kwargs)

        with TemporaryDirectory() as folder, patch.object(httpx.Client, "send", send):
            root = Path(folder) / "run"
            report = probe.probe(KEY, root)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["corrected_steps"], [1])
            self.assertEqual(len(correction.requests), 1)
            self.assertEqual(len(model.requests), 3)
            self.assertEqual(json.loads((root / "explore/posts.json").read_bytes()), [ae.ev.INPUTS])
            self.assertEqual(json.loads(model.answer)["plan"]["steps"][0]["type"], "browser")
            self.assertEqual(list(report["cases"]), CASES)

    def reverse_pairs(self):
        for step in self.steps[1:6]:
            step["action"], step["type"] = step["type"], step["action"]

    def test_only_reversed_pairs_need_no_model(self):
        self.steps[:] = deepcopy(self.valid["steps"])
        self.reverse_pairs()
        with self.assertRaises(ValueError):
            probe.approve(**self.proposed)
        report, folder = self.finish([])
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["reversed_steps"], [
            dict(index=i, action=self.steps[i-1]["action"], type=self.steps[i-1]["type"])
            for i in range(2, 7)])
        for case in CASES:
            self.assertEqual(json.loads((folder / case / "plans/accounts/plan.json").read_bytes()), self.valid)

    def test_reversed_and_missing_inputs_share_one_correction(self):
        self.reverse_pairs()
        report, _ = self.finish([3, 4, 5])
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["corrected_steps"], [3, 4, 5])
        self.assertEqual([s["index"] for s in report["reversed_steps"]], [2, 3, 4, 5, 6])

    def test_reversed_pairs_never_bypass_approval(self):
        self.reverse_pairs()
        self.rejected([], explored=False)
        for change in (dict(selector="#other"), dict(extra=True), dict(action="command"),
                       dict(action="focus"), dict(action={"name": "fill"})):
            with self.subTest(change=change):
                original = self.steps[2]
                self.steps[2] = dict(original, **change)
                self.rejected([])
                self.steps[2] = original
        self.steps[2] = None
        self.rejected([])

    def test_first_step_only(self):
        self.steps[2:5] = deepcopy(self.valid["steps"][2:5])
        self.steps[0]["type"] = "browser"
        report, _ = self.finish([1])
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["corrected_steps"], [1])

    def rejected(self, indices, **kwargs):
        with patch.object(probe, "replay_approved", side_effect=AssertionError("unexpected replay")) as replay:
            report, root = self.finish(indices, **kwargs)
        replay.assert_not_called()
        self.assertFalse(report["ok"], report)
        self.assertEqual(report["skipped"], CASES)
        self.assertFalse(list(root.rglob("plan.json")))

    def test_no_request_before_full_approval_of_other_fields(self):
        self.rejected([], explored=False)
        self.steps.insert(6, self.steps[5].copy())
        self.rejected([])
        self.steps.pop(6)
        self.steps[2]["value"] = "{{password}}"
        self.rejected([])
        self.steps[:] = deepcopy(self.valid["steps"])
        self.steps[0]["type"] = "other"
        self.rejected([])

    def test_incomplete_or_unrelated_changes_never_replay(self):
        self.steps[0]["type"] = "browser"
        indices = [1, 3, 4, 5]
        for name, mutate in {
            "duplicate": lambda items: items.append(items[0]),
            "missing": lambda items: items.pop(),
            "boolean": lambda items: items[0].update(index=True),
            "description": lambda items: items[1]["step"].update(description="改写描述"),
            "extra": lambda items: items.extend(self.replacements([2])),
            "wrong value": lambda items: items[1]["step"].update(value="wrong"),
            "still invalid": lambda items: items[0]["step"].update(type="browser"),
        }.items():
            with self.subTest(name=name):
                changes = self.replacements(indices)
                mutate(changes)
                self.rejected(indices, changes=changes)

    def test_unsafe_or_truncated_stream_never_replays(self):
        for mode in ("tool", "truncated", "echo"):
            with self.subTest(mode=mode):
                self.rejected([3, 4, 5], mode=mode)


if __name__ == "__main__":
    unittest.main()
