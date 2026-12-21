"""Offline fixtures for the blind experiment reader."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, main

from blind_metrics import CASES, measure, read, summarize


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class Metrics(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for n, case in enumerate(CASES, 1):
            folder = self.root / str(n)
            save(folder / "manifest.json", dict(phase=1, cases=[n], model="fixture"))
            save(folder / case.slug / "failure.json", {"reason": "unfinished stream"})
        self.case = case = CASES[0]
        self.folder = self.root / "1" / case.slug
        self.export = self.folder / "plans/report/output/text/result.txt"
        self.export.parent.mkdir(parents=True)
        self.export.write_text(case.expected, encoding="utf-8")
        clicks = [] if case.target is None else [case.target]
        save(self.folder / "observation.json", [dict(inputs=case.inputs, fills=[1] * len(case.inputs),
             clicks=clicks, operations=len(case.inputs) + len(clicks), text=case.expected)])
        self.receipt = dict(ok=True, path=str(self.export), content_complete=True,
                            truncated=False, content=case.expected)

    def test_read_without_delivery(self):
        save(self.folder / "tool-01.json", dict(name="read_output_artifact", result=self.receipt))
        save(self.folder / "tool-02.json", dict(name="grep_project_text"))
        save(self.folder / "tool-03.json", dict(name="read_action_handbook"))
        result = summarize(self.root, 1)
        self.assertEqual(result["errors"], {"unfinished stream": len(CASES)})
        self.assertEqual(result["read_without_final"], [self.case.slug])
        self.assertEqual([result[k] for k in ("page_file", "read_back", "final", "searches")], [1, 1, 0, 2])
        self.assertEqual(result["median_searches"], 0)
        self.assertFalse((self.folder / ".keygen").exists())

    def test_wrong_or_incomplete_read(self):
        for change in [dict(content="wrong"), dict(content_complete=False), dict(truncated=True),
                       dict(path="other"), dict(ok=False)]:
            save(self.folder / "tool-01.json", dict(name="read_output_artifact", result=self.receipt | change))
            self.assertFalse(measure(self.folder, self.case)["read_back"])

    def test_terminal_evidence(self):
        report = self.folder / "report.json"
        save(report, dict(final=True, answer=self.case.expected))
        with self.assertRaises(ValueError):
            measure(self.folder, self.case)
        (self.folder / "failure.json").unlink()
        self.assertTrue(measure(self.folder, self.case)["final"])
        for answer in ["", "wrong", None]:
            save(report, dict(final=True, answer=answer))
            with self.assertRaises(ValueError):
                measure(self.folder, self.case)
        save(report, dict(final=True, answer=self.case.expected))
        self.export.write_text("wrong", encoding="utf-8")
        with self.assertRaises(ValueError):
            measure(self.folder, self.case)

    def test_inconsistent_batches(self):
        for change in [dict(cases=[2]), dict(cases=[0]), dict(phase=2), dict(model="other")]:
            save(self.root / "1/manifest.json", dict(phase=1, cases=[1], model="fixture") | change)
            with self.assertRaises(ValueError):
                summarize(self.root, 1)


class Delivery(TestCase):
    def setUp(self):
        Metrics.setUp(self)
        self.entry = self.folder / "plans/report/plan.json"
        save(self.entry, {"name": "demo"})
        self.directory = self.entry.parent / "output/test-r1"
        self.result = dict(status="passed", plan_path=str(self.entry), output_dir=str(self.directory))
        save(self.directory / "result.json", self.result)
        self.report = dict(first=True, final=True, answer=self.case.expected, export=self.case.expected,
                           pages=read(self.folder / "observation.json"), executions=1, repeats_blocked=0,
                           human_interventions=0)
        (self.folder / "failure.json").unlink()
        save(self.folder / "report.json", self.report)
        save(self.folder / "answer.json", self.case.expected)
        args = dict(plan_path=str(self.entry))
        self.request = dict(names=["run_plan"], finish="tool_calls", done=True, arguments={"0": json.dumps(args)})
        save(self.folder / "reply-01.json", self.request)
        self.run = dict(name="run_plan", args=args, result=dict(ok=True, run_id="r1", result=self.result))
        self.receipt.update(relative_path="text/result.txt", requested_relative_path="text/result.txt")
        self.artifact = dict(name="read_output_artifact", args=dict(args, relative_path="text/result.txt"),
                             result=self.receipt)
        save(self.folder / "tool-01.json", self.run)
        save(self.folder / "tool-02.json", self.artifact)
        self.db = self.folder / ".keygen/ai-runs.sqlite"
        self.db.parent.mkdir()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE runs(run_id,entry,output_dir,status,decision)")
            db.execute("INSERT INTO runs VALUES('r1',?,?,'completed',NULL)", (str(self.entry), str(self.directory)))

    def check(self, expected=False):
        row = measure(self.folder, self.case)
        self.assertTrue(row["final"])
        self.assertEqual(row["verified_delivery"], expected, row)
        self.assertEqual(bool(row["issues"]), not expected)

    def test_read_order_and_replay(self):
        self.check(True)
        (self.folder / "tool-02.json").unlink()
        self.check()
        save(self.folder / "tool-01.json", self.artifact)
        save(self.folder / "tool-02.json", self.run)
        self.check()
        save(self.folder / "tool-03.json", self.artifact)
        self.check(True)
        save(self.folder / "tool-04.json", self.run)
        self.check()

    def test_partial_or_fallback(self):
        for change in (dict(content_complete=False), dict(truncated=True), dict(path_resolution="fallback"),
                       dict(requested_relative_path="other"), dict(path="other"), dict(content="other")):
            save(self.folder / "tool-02.json", dict(self.artifact, result=self.receipt | change))
            self.check()

    def test_prior_rejection_must_match(self):
        save(self.folder / "reply-02.json", self.request)
        self.check()
        args = {"plan_path": {"ref": "01234567"}}
        save(self.folder / "reply-01.json", dict(self.request, arguments={"0": json.dumps(args)}))
        rejected = self.folder / "rejected-reference-01.json"
        save(rejected, dict(id="old", name="run_plan", args={}))
        self.check()
        save(rejected, dict(id="old", name="run_plan", args=args))
        self.check(True)

    def test_prior_encoded_rejection_requires_complete_pair(self):
        args = dict(plan_path='{"ref": "abcd1234"}')
        offer = dict(ref="12345678", plan_path=str(self.entry))
        first = dict(self.request, id="old", offer=offer, arguments={"0": json.dumps(args)})
        save(self.folder / "reply-01.json", first)
        save(self.folder / "reply-02.json", self.request)
        self.check()
        call = dict(id="old", function=dict(name="run_plan", arguments=json.dumps(args)))
        assistant = dict(role="assistant", tool_calls=[call])
        feedback = dict(tool="run_plan", error_type="invalid_arguments", ok=False, executed=False)
        receipt = dict(role="tool", tool_call_id="old", content=json.dumps(feedback))
        record = dict(offer=offer, pair=[assistant, receipt])
        path = self.folder / "rejected-string-01.json"
        save(path, record)
        self.check(True)
        for change in [dict(id="other"), dict(offer=dict(offer, ref="87654321")),
                       dict(offer=dict(offer, plan_path="other")), dict(names=["run_plan", "run_plan"])]:
            save(self.folder / "reply-01.json", first | change)
            self.check()
        save(self.folder / "reply-01.json", first)
        for wrong in [dict(call, id="other"), dict(call, function=dict(call["function"], arguments="{}"))]:
            save(path, dict(record, pair=[dict(assistant, tool_calls=[wrong]), receipt]))
            self.check()
        for change in [dict(tool_call_id="other"), dict(content="{}"),
                       dict(content=json.dumps(feedback | dict(executed=True)))]:
            save(path, dict(record, pair=[assistant, receipt | change]))
            self.check()
        save(path, record)
        for prefix in ["sent-run", "reference", "rejected-reference"]:
            conflict = self.folder / f"{prefix}-01.json"
            save(conflict, {})
            self.check()
            conflict.unlink()
        save(self.folder / "reply-03.json", self.request)
        save(self.folder / "reply-02.json", dict(first, id="next"))
        self.check()
        save(self.folder / "rejected-string-02.json", dict(record, pair=[
            dict(assistant, tool_calls=[dict(call, id="next")]), dict(receipt, tool_call_id="next")]))
        self.check(True)

    def test_journal(self):
        for change in ("status='unknown'", "decision='compensated'", "entry='other'", "run_id='r2'",
                       "output_dir='other'"):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE runs SET " + change)
            self.check()
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE runs SET run_id='r1',entry=?,output_dir=?,status='completed',decision=NULL",
                           (str(self.entry), str(self.directory)))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO runs SELECT * FROM runs")
        self.check()
        self.db.unlink()
        self.check()
        self.assertFalse(self.db.exists())

    def test_evidence_conflict(self):
        for change in (dict(executions=2), dict(human_interventions=1), dict(repeats_blocked=1),
                       dict(export="wrong"), dict(pages=[])):
            save(self.folder / "report.json", self.report | change)
            self.check()
        save(self.folder / "report.json", self.report)
        save(self.folder / "answer.json", "wrong")
        self.check()
        save(self.folder / "answer.json", self.case.expected)
        save(self.directory / "result.json", dict(self.result, status="failed"))
        self.check()


if __name__ == "__main__":
    main()
