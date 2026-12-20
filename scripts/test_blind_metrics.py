"""Offline fixtures for the blind experiment reader."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main

from blind_metrics import CASES, measure, summarize


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class Metrics(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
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
        result = summarize(self.root, 1)
        self.assertEqual(result["errors"], {"unfinished stream": len(CASES)})
        self.assertEqual(result["read_without_final"], [self.case.slug])
        self.assertEqual([result[k] for k in ("page_file", "read_back", "final", "searches")], [1, 1, 0, 1])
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


if __name__ == "__main__":
    main()
