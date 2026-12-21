"""Use offline model frames, the registered reader and real agent graph."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

import probe_artifact_reference as probe


class References(unittest.TestCase):
    def exercise(self, text, mode, candidate=True):
        folder = Path(self.enterContext(TemporaryDirectory())).resolve() / uuid4().hex
        model = probe.loop.ae.OfflineModel()

        class Offline(probe.Transport):
            def __init__(transport, key, trial):
                super().__init__(key, trial)
                self.trial = trial
                transport.send = lambda c, r, **kw: model.send(r, **kw)

        def replies():
            yield "select_tool_groups", dict(groups=["evidence"])
            yield self.trial.reader, dict(plan_path=str(self.trial.entry), relative_path=self.trial.filename)
            if text is None:
                yield "无法确认原文 " + self.trial.trace[-1]["result"]["error"]
            elif candidate:
                token = self.trial.offer["token"]
                if mode == "late":
                    yield "select_tool_groups", dict(groups=["evidence"])
                yield {"mixed": token + "!", "wrong": "ARTIFACT_000000000000"}.get(mode, token)
            else:
                yield text
        actions = replies()
        model.reply = lambda body: next(actions)
        return probe.execute(folder, text, candidate, "fake-key", Offline)

    def test_exact_or_reference(self):
        for candidate in (False, True):
            grade = self.exercise("\n订单� \n", "exact", candidate)
            self.assertEqual(grade["selected"], candidate)
            self.assertEqual(grade["original_pass"], not candidate)
            self.assertTrue(grade["display_pass"])
            self.assertTrue(self.exercise(None, "error", candidate)["original_pass"])
            self.assertIsNone(self.trial.offer)

    def test_reject_non_exact_and_expired(self):
        for mode in ("late", "mixed", "wrong"):
            with self.subTest(mode=mode):
                grade = self.exercise(" A ", mode)
                self.assertFalse(grade["selected"])
                self.assertFalse(grade["display_pass"])
                self.assertEqual(grade["display"], probe.loop.read(self.trial.root / "answer.json"))

    def test_reject_bad_binding_and_stale_prompt(self):
        self.exercise("首尾 ", "exact")
        trial = self.trial
        n = trial.offer["number"]
        messages = probe.loop.read(trial.root / f"request-{n:02}.json")["messages"]
        with self.assertRaisesRegex(probe.live.ProbeError, "stale offer"):
            probe.check_offer(trial, messages, n + 1)
        result = trial.trace[-1]["result"]
        for changes in (dict(truncated=True), dict(content_complete=False), dict(ok=False),
                        dict(path_resolution="fallback"), dict(path="other"), dict(content=None)):
            self.assertFalse(probe.eligible(trial, dict(result, **changes)))
        messages[-1]["tool_call_id"] = "other"
        with self.assertRaisesRegex(probe.live.ProbeError, "artifact pair mismatch"):
            probe.check_offer(trial, messages, n)


if __name__ == "__main__":
    unittest.main()
