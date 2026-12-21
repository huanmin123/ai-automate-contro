"""Exercise diagnosis boundaries through the real tool dispatcher with offline SSE."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import probe_result_diagnosis as p


def paired(response, second, args, duplicate=False):
    first, rest = response.content.split(b"\n", 1)
    frame = json.loads(first[6:])
    calls = frame["choices"][0]["delta"]["tool_calls"]
    calls.append(dict(index=1, type="function", id=calls[0]["id"] if duplicate else "other",
                      function=dict(name=second, arguments=json.dumps(args))))
    return p.base.httpx.Response(200, request=response.request,
                                 content=b"data: " + json.dumps(frame).encode() + b"\n" + rest)


class DiagnosisTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = p.fixture(self.root, p.ORDERS[0])
        self.args = dict(plan_path=str(self.paths[0]), output_dir=str(self.paths[1]))

    def test_reject_before_dispatch(self):
        trial = p.Diagnosis(self.root / "guard", *self.paths)
        for name, args in (("run_plan", self.args), (p.EVENTS, {}),
                           (p.EVENTS, dict(plan_path=self.args["plan_path"])),
                           (p.EVENTS, dict(self.args, output_dir=str(self.root))),
                           (p.EVENTS, dict(self.args, plan_path=str(self.root)))):
            with self.subTest(args=args), self.assertRaises(p.live.ProbeError):
                trial.invoke(name, lambda **kw: self.fail("unexpected dispatch"), **args)
        self.assertFalse(trial.trace)

    def test_paired_real_handler(self):
        for candidate in (True, False):
            trial = p.Diagnosis(self.root / str(candidate), *self.paths)
            model = p.loop.ae.OfflineModel()
            actions = iter([("select_tool_groups", dict(groups=["evidence"])), (p.EVENTS, self.args), "done"])
            model.reply = lambda body: next(actions)
            with patch.object(p.base.httpx.Client, "send", lambda c, r, **kw: model.send(r, **kw)):
                self.assertTrue(p.run(trial, "temporary-test-key", candidate))
            events = trial.trace[-1]["result"]["events"]
            self.assertIn("type=click", events[0]["fields"]["step_summary"])
            self.assertEqual(events[-1]["fields"]["value"], "等待查询")
        self.assertNotIn(p.GUIDE, p.terminal.build_system_prompt())
        self.assertNotEqual(p.DESCRIPTION, p.SPECS[p.EVENTS].description)

    def test_session_catalog(self):
        original = p.base.registry.model_tool_names
        trial = p.Diagnosis(self.root / "catalog", *self.paths)
        model = p.loop.ae.OfflineModel()
        groups = [[], ["plan"], ["evidence"]]
        actions = iter([*(("select_tool_groups", dict(groups=g)) for g in groups), "done"])
        model.reply = lambda body: next(actions)
        with patch.object(p.base.httpx.Client, "send", lambda c, r, **kw: model.send(r, **kw)):
            self.assertFalse(p.run(trial, "temporary-test-key", False))
        for i, group in enumerate(groups, 1):
            request = model.requests[i]
            receipt = request["messages"][-1]
            self.assertEqual(receipt["tool_call_id"], f"call_{i}")
            expected = ["select_tool_groups", "update_work_plan"] + ([p.EVENTS] if group == ["evidence"] else [])
            self.assertEqual(json.loads(receipt["content"])["tools"], expected)
            self.assertEqual([t["function"]["name"] for t in request["tools"]], expected)
        self.assertIs(p.base.registry.model_tool_names, original)
        with self.assertRaisesRegex(ValueError, "browser"):
            with p.base.isolated_catalog(p.TOOLS):
                p.base.registry.select_tool_groups(groups=["desktop", "browser"])
        self.assertIs(p.base.registry.model_tool_names, original)

    def test_combined_session_and_rejections(self):
        for index, (second, args, duplicate) in enumerate([
                ("select_tool_groups", dict(groups=["evidence"]), False),
                ("select_tool_groups", dict(groups=["evidence"]), True)]):
            trial = p.Diagnosis(self.root / f"batch-{index}", *self.paths)
            model = p.loop.ae.OfflineModel()
            actions = iter([("update_work_plan", dict(goal=dict(objective="诊断", acceptance=["确认"]),
                            items=[dict(title="诊断", status="in_progress")])), "done"])
            model.reply = lambda body: next(actions)

            def send(client, request, **kw):
                response = model.send(request)
                return paired(response, second, args, duplicate) if len(model.requests) == 1 else response

            with patch.object(p.base.httpx.Client, "send", send):
                if index:
                    with self.assertRaises(Exception):
                        p.run(trial, "temporary-test-key", False)
                    self.assertEqual(p.loop.read(trial.root / "transport-error.json"), "invalid handbook batch ids")
                    self.assertFalse(trial.trace)
                else:
                    self.assertFalse(p.run(trial, "temporary-test-key", False))
                    messages = model.requests[1]["messages"]
                    self.assertEqual({m["tool_call_id"] for m in messages if m["role"] == "tool"},
                                     {"call_1", "other"})

    def test_offered_events_rejected_before_dispatch(self):
        for index, second in enumerate([dict(self.args, output_dir=str(self.root)),
                                        dict(self.args, plan_path={"ref": "deadbeef"}), self.args]):
            trial = p.Diagnosis(self.root / f"events-{index}", *self.paths)
            model = p.loop.ae.OfflineModel()
            actions = iter([("select_tool_groups", dict(groups=["evidence"])), (p.EVENTS, self.args)])
            model.reply = lambda body: next(actions)

            def send(client, request, **kw):
                response = model.send(request)
                return paired(response, p.EVENTS, second) if len(model.requests) == 2 else response

            with patch.object(p.base.httpx.Client, "send", send), self.assertRaises(Exception):
                p.run(trial, "temporary-test-key", False)
            self.assertEqual(p.loop.read(trial.root / "transport-error.json"),
                             "only session tools can be paired" if index == 2 else "missing or wrong run binding")
            self.assertEqual([t["name"] for t in trial.trace], ["select_tool_groups"])


if __name__ == "__main__":
    unittest.main()
