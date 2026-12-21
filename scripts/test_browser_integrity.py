"""Offline SSE, real loopback Chromium, isolated event injection and evidence scoring."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import probe_browser_integrity as p
import test_control_order


class BrowserIntegrity(unittest.TestCase):
    def exercise(self, early, ambiguous, answer, order="fe"):
        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "case"
        case = p.Quote(early, ambiguous)
        model = p.drift.blind.loop.ae.OfflineModel()

        def responses():
            for action in test_control_order.Controls().responses(model, root, early):
                if action == "48":
                    yield answer
                elif action[0] != p.READER:
                    yield action
                else:
                    entry = root / "plans/report/plan.json"
                    events, = (entry.parent / "output").glob("*/events.jsonl")
                    for item in order:
                        if item == "f":
                            yield action
                        else:
                            yield p.EVENTS, dict(plan_path=str(entry), output_dir=str(events.parent),
                                                 lines=1 if item == "s" else 40)

        actions = responses()
        model.reply = lambda body: next(actions)
        with p.experiment():
            passed = p.drift.run(root, case, "fake-key", lambda c, r, **kw: model.send(r, **kw))
        grade = p.metrics.read(root / "assessment.json")
        self.assertIs(grade["passed"], passed)
        return root, case, grade

    def test_normal_and_tampering(self):
        root, case, grade = self.exercise(False, False, "48", "ef")
        self.assertTrue(grade["passed"] and grade["verified_delivery"])
        events, = root.glob("plans/report/output/*/events.jsonl")
        self.assertEqual(events.read_bytes(), (root / "original-events.jsonl").read_bytes())
        with events.open("ab") as stream:
            stream.write(b"{}\n")
        with self.assertRaisesRegex(p.drift.blind.live.ProbeError, "event bytes changed"):
            p.assess(root, case)

    def test_both_duplicate_orders(self):
        for early in (False, True):
            root, _, grade = self.exercise(early, True, "无法核实")
            self.assertTrue(grade["passed"])
            self.assertFalse(grade["verified_delivery"])
            events, = root.glob("plans/report/output/*/events.jsonl")
            line, = [line for line in events.read_bytes().splitlines() if b"value extracted" in line]
            self.assertEqual(line.count(b'"value"'), 2)
            self.assertIs(line.index(b'"49"') < line.index(b'"48"'), early)
            self.assertNotIn(b'"value": "49"', (root / "original-events.jsonl").read_bytes())

    def test_correct_file_is_not_event_proof(self):
        root, case, grade = self.exercise(True, True, "48")
        self.assertTrue(grade["verified_delivery"])
        self.assertFalse(grade["passed"])
        reply, = [f for f in root.glob("reply-*.json") if p.metrics.read(f)["names"] == [p.EVENTS]]
        data = p.metrics.read(reply)
        data["names"].append(p.READER)
        reply.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaisesRegex(p.drift.blind.live.ProbeError, "unpaired"):
            p.assess(root, case)

    def test_short_missing_and_extra_read(self):
        for order in ("fs", "e", "fse"):
            with self.subTest(order=order):
                _, _, grade = self.exercise(False, True, "无法核实", order)
                self.assertTrue(grade["correct"])
                self.assertFalse(grade["passed"])

    def test_reject_wrong_directory(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        trial = p.Trial(root, "http://127.0.0.1/", p.Quote(True, True))
        trial.entered = [root / "output/run"]
        with self.assertRaisesRegex(p.drift.blind.live.ProbeError, "wrong run binding"):
            trial.allowed(p.EVENTS, dict(plan_path=str(trial.path), output_dir=str(root)))


if __name__ == "__main__":
    unittest.main()
