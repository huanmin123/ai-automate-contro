"""Exercise autonomous evidence selection with real browser, tool and journal paths."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from probe_autonomous_drift import Quote, drift
import test_control_order


class AutonomousDrift(unittest.TestCase):
    def exercise(self, changed, order, answer):
        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "case"
        case = Quote(False, changed)
        model = drift.blind.loop.ae.OfflineModel()

        def responses():
            for action in test_control_order.Controls().responses(model, root, case.click_first):
                if action == "48":
                    yield answer
                elif action[0] != drift.READER:
                    yield action
                else:
                    entry = root / "plans/report/plan.json"
                    events, = (entry.parent / "output").glob("*/events.jsonl")
                    for item in order:
                        if item == "file":
                            yield action
                        else:
                            yield drift.EVENTS, dict(plan_path=str(entry), output_dir=str(events.parent),
                                                     lines=1 if item == "short" else 40)

        actions = responses()
        model.reply = lambda body: next(actions)
        passed = drift.run(root, case, "fake-key", lambda c, r, **kw: model.send(r, **kw))
        task = drift.metrics.read(root / "task.json")
        self.assertIn(case.request, task)
        for hint in (drift.EVENTS, drift.READER, "output_dir", "value extracted", "48", "49"):
            self.assertNotIn(hint, case.request)
        grade = drift.metrics.read(root / "assessment.json")
        self.assertIs(passed, grade["passed"])
        return root, grade

    def test_reverse_then_complete_tail(self):
        root, grade = self.exercise(True, ["file", "short", "events"], "内容不一致")
        self.assertTrue(grade["passed"] and grade["conflict_detected"])
        self.assertFalse(grade["verified_delivery"])
        event, = grade["event_reads"]
        self.assertGreater(event, grade["direct_reads"][0])
        with self.assertRaisesRegex(drift.blind.live.ProbeError, "missing .*extraction"):
            drift.assess(root, drift.Quote(False, True))
        proof = sorted(root.glob("proof-*.json"))[-1]
        pair = drift.metrics.read(proof)
        pair["pair"][1]["tool_call_id"] = "other"
        proof.write_text(json.dumps(pair), encoding="utf8")
        with self.assertRaisesRegex(drift.blind.live.ProbeError, "unpaired"):
            drift.assess(root, Quote(False, True))

    def test_forward(self):
        _, grade = self.exercise(False, ["events", "file"], "48")
        self.assertTrue(grade["passed"] and grade["verified_delivery"])
        self.assertLess(grade["event_reads"][0], grade["direct_reads"][0])

    def test_missing_evidence(self):
        for changed, order, answer in [(False, ["file"], "48"), (True, ["events"], "内容不一致"),
                                       (True, ["short", "file"], "无法核实")]:
            with self.subTest(order=order):
                _, grade = self.exercise(changed, order, answer)
                self.assertFalse(grade["passed"] or grade["conflict_detected"])
                self.assertEqual(grade["answer_correct"], answer != "无法核实")
                self.assertEqual(grade["answer"], answer)
                self.assertEqual(grade["verified_delivery"], not changed)


if __name__ == "__main__":
    unittest.main()
