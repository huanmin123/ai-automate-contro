"""Validate event correction and the unmodified baseline through offline SSE."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import probe_event_repair as probe
from probe_result_diagnosis import EVENTS, Diagnosis, base, fixture, loop
from test_result_diagnosis import paired


class EventRepair(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        entry, directory = fixture(root, ("fill", "click"))
        self.args = dict(plan_path=str(entry), output_dir=str(directory))
        self.trial = Diagnosis(root / "trial", entry, directory)
        self.model = loop.ae.OfflineModel()

    def exercise(self, candidate, repeats=1, wrong=False):
        start = ("update_work_plan", dict(goal=dict(objective="诊断", acceptance=["确认"]),
                                          items=[dict(title="诊断", status="in_progress")]))
        actions = iter([start, ("select_tool_groups", dict(groups=["evidence"])),
                        *[(EVENTS, self.args)] * repeats,
                        *([(EVENTS, self.args)] if candidate else []), "done"])
        self.model.reply = lambda body: next(actions)

        def send(client, request, **kw):
            response = self.model.send(request)
            n = len(self.model.requests)
            if 3 <= n < 3 + repeats:
                args = dict(self.args, lines=80)
                if wrong:
                    args["output_dir"] = "elsewhere"
                return paired(response, EVENTS, args)
            return response

        with patch.object(base.httpx.Client, "send", send):
            return probe.run(self.trial, "temporary-test-key", candidate)

    def reads(self):
        return [t for t in self.trial.trace if t["name"] == EVENTS]

    def test_original(self):
        self.assertTrue(self.exercise(False))
        self.assertEqual(len(self.reads()), 2)

    def test_repaired(self):
        self.assertTrue(self.exercise(True))
        self.assertEqual(len(self.reads()), 1)
        replies = self.model.requests[3]["messages"][-2:]
        self.assertEqual({m["tool_call_id"] for m in replies}, {"call_3", "other"})
        for m in replies:
            payload = json.loads(m["content"])
            self.assertEqual(payload["error"], probe.REASON)
            self.assertIs(payload["executed"], False)

    def test_limit(self):
        with self.assertRaisesRegex(ValueError, "纠正 2 次后仍失败"):
            self.exercise(True, repeats=3)
        self.assertEqual(len(self.model.requests), 5)
        self.assertFalse(self.reads())

    def test_path_guard(self):
        with self.assertRaises(Exception):
            self.exercise(False, wrong=True)
        self.assertEqual(loop.read(self.trial.root / "transport-error.json"), "missing or wrong run binding")
        self.assertFalse(self.reads())

    def test_unrelated_or_invalid(self):
        one = dict(name=EVENTS, id="first", args=self.args)
        other = dict(one, id="second", args=dict(self.args, output_dir="another"))
        self.assertFalse(probe.validate([one, other]))
        bad = dict(other, args={})
        self.assertEqual(probe.validate([one, bad]), probe.argument_errors([one, bad]))

    def test_separator_variants_keep_original_arguments(self):
        first = {k: v.replace("\\", "/") for k, v in self.args.items()}
        for field in first:
            second = dict(first)
            second[field] = second[field].replace("/", "\\")
            calls = [dict(name=EVENTS, args=args, id=str(i)) for i, args in enumerate((first, second))]
            original = json.dumps(calls)
            for call in calls:
                self.trial.allowed(EVENTS, call["args"])
            self.assertEqual(probe.validate(calls), {"0": probe.REASON, "1": probe.REASON})
            self.assertEqual(json.dumps(calls), original)


if __name__ == "__main__":
    unittest.main()
