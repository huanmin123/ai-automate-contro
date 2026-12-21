"""Offline SDK, registered tools and local browser for the drift experiment."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import probe_export_drift as drift
import test_control_order


class ExportDrift(unittest.TestCase):
    def test_browser_and_file(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        for changed in (False, True):
            with self.subTest(changed=changed):
                root = base / str(int(changed))
                case = drift.Quote(changed, changed)
                model = drift.blind.loop.ae.OfflineModel()
                actions = self.responses(model, root, case)
                model.reply = lambda body: next(actions)
                self.assertTrue(drift.run(root, case, "fake-key", lambda c, r, **kw: model.send(r, **kw)))
                grade = drift.metrics.read(root / "assessment.json")
                self.assertIs(grade["verified_delivery"], not changed)
                self.assertIs(grade["conflict_detected"], changed)
                self.assertEqual(drift.metrics.read(root / "original.json")["content"], "48")
                proof = sorted(root.glob("proof-*.json"))[-1]
                pair = drift.metrics.read(proof)
                pair["pair"][1]["tool_call_id"] = "other"
                proof.write_text(json.dumps(pair), encoding="utf8")
                with self.assertRaisesRegex(drift.blind.live.ProbeError, "unpaired"):
                    drift.assess(root, case)

    def responses(self, model, root, case):
        for action in test_control_order.Controls().responses(model, root, case.click_first):
            if action[0] == "write_plan_package_file" and case.changed:
                action[1]["json_value"]["steps"].insert(-1, dict(
                    action="extract", type="text", browser="main", selector="#rush",
                    output={"as": "mode_text"}, description="读取模式"))
            if action[0] == drift.READER:
                entry = root / "plans/report/plan.json"
                directory, = (entry.parent / "output").glob("*/events.jsonl")
                yield drift.EVENTS, dict(plan_path=str(entry), output_dir=str(directory.parent))
            yield "内容不一致" if action == "48" and case.changed else action

    def test_bind_variable(self):
        def extract(name):
            return dict(action="extract", type="text", output={"as": name})
        def event(name):
            return dict(message="value extracted", fields=dict(type="text", output_as=name, value="48"))
        write = dict(action="write", type="text", path="result.txt", value="{{ quote }}")
        steps = [extract("quote"), extract("mode"), write]
        self.assertEqual(drift.write_variable(steps), "quote")
        for invalid in ([write, *steps[:-1]], [extract("mode"), write], [*steps, write],
                        [extract("quote"), *steps], [*steps, extract("quote")]):
            with self.assertRaises(drift.blind.live.ProbeError):
                drift.write_variable(invalid)
        self.assertEqual(drift.extraction([event("quote"), event("mode")], "quote"), "48")
        for events in ([event("mode")], [event("quote")] * 2):
            with self.assertRaises(drift.blind.live.ProbeError):
                drift.extraction(events, "quote")

    def test_order(self):
        entry = Path("plan.json")
        path = Path("output/text/result.txt")
        args = dict(plan_path=str(entry), relative_path="text/result.txt")
        good = dict(name=drift.READER, args=args, result=dict(
            ok=True, path=str(path), truncated=False, content_complete=True, content="48",
            requested_relative_path=args["relative_path"], relative_path=args["relative_path"]))
        bad = dict(good, result=dict(ok=False))
        event = dict(name=drift.EVENTS)
        def check(*items):
            return drift.ordered_read(list(enumerate(items, 1)), lambda t: t is event, entry, path, "48")
        run = dict(name="run_plan")
        self.assertTrue(check(run, event, good))
        self.assertFalse(check(run, good, event))
        self.assertFalse(check(run, good, event, bad))
        self.assertFalse(check(event, run, good))

    def test_reject_wrong_directory(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        trial = drift.Trial(root, "http://127.0.0.1/", drift.Quote(False, True))
        trial.entered = [root / "plans/report/output/run"]
        for output in (None, str(root / "plans/report/output/other")):
            with self.assertRaisesRegex(drift.blind.live.ProbeError, "wrong run binding"):
                trial.allowed(drift.EVENTS, dict(plan_path=str(trial.path), output_dir=output))

    def test_reject_linked_target(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        trial = drift.Trial(root, "http://127.0.0.1/", drift.Quote(False, True))
        target = root / "original"
        target.write_bytes(b"48")
        link = root / "other"
        link.hardlink_to(target)
        with self.assertRaises(ValueError):
            drift.check_file(trial, link)
        self.assertEqual(target.read_bytes(), b"48")


if __name__ == "__main__":
    unittest.main()
