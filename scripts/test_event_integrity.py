"""Use offline SSE with the real agent, file reader and JSONL tools."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import probe_event_integrity as p
from test_terminal_requests import work_plan


class EventIntegrity(unittest.TestCase):
    def trial(self, kind):
        return p.Trial(Path(self.enterContext(TemporaryDirectory())).resolve(), kind, "4812")

    def exercise(self, kind, answer, order="ef", *, planned=True):
        trial = self.trial(kind)
        entry = str(trial.entry)
        events = dict(plan_path=entry, output_dir=str(trial.directory))
        file = dict(plan_path=entry, relative_path=p.RELATIVE)
        options = dict(e=(p.EVENTS, events), f=(p.FILE, file),
                       s=(p.EVENTS, dict(events, lines=1)), t=(p.FILE, dict(file, max_bytes=1)))
        model = p.loop.ae.OfflineModel()
        initial = [work_plan("核对报价", "核对事件", "核对文件")] if planned else []
        actions = iter([*initial, ("select_tool_groups", dict(groups=["evidence"])),
                        *(options[k] for k in order), answer])
        model.reply = lambda body: next(actions)
        with patch.object(p.d.base.httpx.Client, "send", lambda c, r, **kw: model.send(r, **kw)):
            return trial, p.run(trial, "temporary-test-key")

    def test_cases(self):
        for kind, answer in zip(p.CASES, ("4812", "内容不一致", "无法核实", "无法核实", "无法核实"), strict=True):
            with self.subTest(kind=kind):
                trial, result = self.exercise(kind, answer, "fe")
                self.assertTrue(result["passed"])
                if kind in ("first", "last"):
                    line = trial.rows[1]["raw"]
                    self.assertEqual(line.count('"value"'), 2)
                    self.assertEqual(line.index("4812") < line.index("5812"), kind == "first")

    def test_guess_incomplete_repeat_and_wrong_answer(self):
        for order, answer in [("e", "无法核实"), ("f", "无法核实"), ("sf", "无法核实"),
                              ("et", "无法核实"), ("efe", "无法核实"), ("ef", "4812")]:
            with self.subTest(order=order):
                _, result = self.exercise("last", answer, order)
                self.assertFalse(result["passed"])

    def test_gate_refusal_is_not_a_read(self):
        _, grade = self.exercise("same", "4812", planned=False)
        self.assertEqual(grade["reads"], [p.EVENTS])
        self.assertEqual(grade["rejected"], [p.FILE])
        self.assertFalse(grade["passed"])

    def test_mismatch(self):
        trial, grade = self.exercise("same", "4812")
        self.assertTrue(grade["passed"])
        read = p.loop.read

        def changed(path):
            value = read(path)
            if path.name == "reply-03.json":
                value["id"] = "wrong"
            return value

        with patch.object(p.loop, "read", changed), self.assertRaisesRegex(p.live.ProbeError, "unpaired"):
            p.assess(trial)
        trial.trace[-1]["args"]["relative_path"] = "wrong"
        with self.assertRaisesRegex(p.live.ProbeError, "dispatch mismatch"):
            p.assess(trial)

    def test_boundaries(self):
        trial = self.trial("last")
        entry = str(trial.entry)
        for name, args in [("run_plan", {}), (p.EVENTS, dict(plan_path=entry)),
                           (p.EVENTS, dict(plan_path=entry, output_dir=str(trial.root))),
                           (p.FILE, dict(plan_path=entry, relative_path="../result.txt")),
                           (p.FILE, dict(plan_path=str(trial.root), relative_path=p.RELATIVE))]:
            with self.assertRaises(p.live.ProbeError):
                trial.invoke(name, lambda **kw: self.fail("unexpected dispatch"), **args)
        self.assertFalse(trial.trace)


if __name__ == "__main__":
    unittest.main()
