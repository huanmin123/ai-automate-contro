"""Real loopback browser, synthetic progress fault and deterministic model replies."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import probe_progress_recovery as probe
import test_control_order as fixture


class Recovery(unittest.TestCase):
    def exercise(self, early, replacement=None):
        folder = Path(self.enterContext(TemporaryDirectory())).resolve() / "case"
        model = probe.blind.loop.ae.OfflineModel()

        def script():
            actions = fixture.Controls().responses(model, folder, early)
            for _ in range(3):
                yield next(actions)
            self.assertEqual(probe.names(model.requests[-1]), [probe.UPDATE])
            self.assertTrue(probe.clean(model.requests[-1]))
            yield replacement or (probe.UPDATE, dict(items=[
                dict(title="探测页面", status="completed"), dict(title="保存库存", status="in_progress")]))
            yield from actions

        replies = script()
        model.reply = lambda body: next(replies)
        case = probe.controls.Quote(early)
        self.case_root = folder
        result = probe.run(folder, case, "isolated-secret", sender=lambda c, r, **kw: model.send(r, **kw))
        self.assertTrue(result)
        self.assertEqual(probe.verify_progress(folder), 3)
        self.assertEqual(len(model.requests), len(list(folder.glob("reply-*.json"))))
        self.assertEqual(probe.read(folder / "resumed.json")["count"],
                         probe.read(folder / "injected.json")["count"] + 1)
        return folder

    def test_recovery_and_evidence(self):
        folder = self.exercise(False)
        self.assertTrue(probe.read(folder / "recovery-result.json")["regenerated"])
        for file, mutate in [
            ("injected", lambda d: d.update(count=2)),
            ("injected", lambda d: d.update(after=2)),
            ("injected", lambda d: d["state"]["goal"].update(objective="other")),
            ("regenerate", lambda d: d["messages"].pop()),
            ("regenerate", lambda d: d["tools"].append(d["tools"][0])),
            ("regenerate", lambda d: d["messages"][0].update(content=probe.FRAGMENT)),
            ("reply-04", lambda d: d.update(id=probe.FAULT_ID)),
            ("reply-04", lambda d: d.update(id="call_1")),
            ("progress-dispatch", lambda d: d.update(id="wrong")),
            ("tool-04", lambda d: d["result"].update(ok=False)),
            ("tool-04", lambda d: d["args"].update(items=[])),
            ("resumed", lambda d: d.update(count=d["count"] + 1)),
            ("resumed", lambda d: d["request"]["messages"][-1].update(tool_call_id="wrong")),
            ("resumed", lambda d: d["request"]["messages"][-1].update(content='{"ok":false}')),
            ("resumed", lambda d: d["request"].update(tools=[])),
            ("resumed", lambda d: d["state"].update(items=[])),
        ]:
            with self.subTest(file=file, mutate=mutate):
                path = folder / (file + ".json")
                original = path.read_bytes()
                changed = json.loads(original)
                mutate(changed)
                try:
                    path.write_text(json.dumps(changed), encoding="utf8")
                    with self.assertRaises((ValueError, probe.blind.live.ProbeError)):
                        probe.verify_progress(folder)
                finally:
                    path.write_bytes(original)
        with self.assertRaises(FileNotFoundError):
            probe.verify_progress(folder / "absent")

    def test_existing_evidence_cannot_be_removed_or_moved(self):
        before = dict(items=[1], goal=dict(objective="task", constraints=[], acceptance=["a", "b"],
                                           status="active", evidence=["", "b"]))
        for evidence in ([], ["b"], ["a", "c"]):
            with self.assertRaises(probe.blind.live.ProbeError):
                probe.verify_goal(before, dict(before, goal=dict(before["goal"], evidence=evidence)))
        probe.verify_goal(before, dict(before, goal=dict(before["goal"], evidence=["a", "b"])))

    def test_recovery_rejects_other_tools(self):
        from openai import APIConnectionError
        with self.assertRaises(APIConnectionError):
            self.exercise(False, ("run_plan", dict(plan_path="outside")))
        self.assertEqual(probe.read(self.case_root / "failure.json")["reason"], "unavailable tool")
        self.assertFalse((self.case_root / "tool-04.json").exists())
        self.assertFalse((self.case_root / "progress-dispatch.json").exists())

    def test_reverse_order(self):
        self.exercise(True)


if __name__ == "__main__":
    unittest.main()
