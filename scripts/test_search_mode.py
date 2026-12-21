"""Check real search dispatch, native evidence and rejection scoring with offline SSE."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import probe_search_mode as p
import probe_search_mode_bound as bound


class SearchMode(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def exercise(self, index, explicit, *queries, probe=p, answer=None):
        trial = probe.Trial(self.root / uuid4().hex, probe.fixture(index), explicit)
        model = p.loop.ae.OfflineModel()
        actions = iter([(p.SEARCH, dict(root_path=p.FILE, **args)) for args in queries]
                       + [trial.case["answer"] if answer is None else answer])
        model.reply = lambda body: next(actions)
        with patch.object(p.d.base.httpx.Client, "send", lambda c, r, **kw: model.send(r, **kw)):
            result = p.run(trial, "temporary-test-key")
        self.assertIs(p.SPECS[p.SEARCH].args_schema, p.GrepProjectTextArgs)
        return trial, result

    def test_bound_paths_and_original_defaults(self):
        self.assertEqual(p.main.__kwdefaults__, dict(make_case=p.fixture, directory="search-mode", trial_type=p.Trial))
        original = p.Trial(self.root / "original", p.fixture(0), False)
        trial = bound.Trial(self.root / "bound", bound.fixture(0), True)
        for args in [dict(root_path="./catalog.md"), dict(root_path=p.FILE, file_glob="*.md")]:
            original.allowed(p.SEARCH, args)
            with self.assertRaises(p.live.ProbeError):
                trial.invoke(p.SEARCH, lambda **kw: self.fail("unexpected dispatch"), **args)
        for args in [dict(root_path=p.FILE), dict(root_path=p.FILE, file_glob="")]:
            trial.allowed(p.SEARCH, args)

    def test_bound_codes(self):
        for index, pattern in enumerate(["shipped|failed", "^## ", "A|B", "A.B"]):
            trial, result = self.exercise(index, bool(index % 2), dict(pattern=pattern, literal=index >= 2),
                                          probe=bound)
            self.assertTrue(result["passed"])
            self.assertIn("code=", trial.task)
            self.assertEqual([line.split(" code=")[1] for line in trial.case["lines"][::2]],
                             trial.case["answer"].split(","))

    def test_bound_counterexamples(self):
        _, extra = self.exercise(1, True, dict(pattern="^##", literal=False), probe=bound)
        self.assertTrue(extra["correct"])
        self.assertFalse(extra["passed"])
        _, numbers = self.exercise(3, False, dict(pattern="A.B"), probe=bound, answer="1,3")
        self.assertFalse(numbers["correct"])
        self.assertFalse(numbers["passed"])

    def test_modes(self):
        for index, pattern in enumerate(["shipped|failed", "^## ", "A|B", "A.B"]):
            for explicit in (True, False):
                with self.subTest(index=index, explicit=explicit):
                    args = dict(pattern=pattern)
                    if explicit or index < 2:
                        args["literal"] = index >= 2
                    _, result = self.exercise(index, explicit, args)
                    self.assertTrue(result["passed"])

    def test_false_positives_and_empty(self):
        for index, pattern, literal in [(3, "A.B", False), (2, "A|B", False), (0, "shipped|failed", True)]:
            _, result = self.exercise(index, True, dict(pattern=pattern, literal=literal))
            self.assertTrue(result["correct"])
            self.assertFalse(result["passed"])
            self.assertEqual(result["misses"], int(literal))

    def test_rejected_then_corrected(self):
        _, result = self.exercise(2, True, dict(pattern="A|B"), dict(pattern="A|B", literal=True))
        self.assertTrue(result["repeated"])
        self.assertFalse(result["passed"])
        self.assertEqual(result["dispatched"], 1)

    def test_boundary(self):
        trial = p.Trial(self.root / "guard", p.fixture(0), False)
        for args in [{}, dict(root_path="."), dict(root_path="../catalog.md"), dict(root_path=p.FILE, include_output=True)]:
            with self.assertRaises(p.live.ProbeError):
                trial.invoke(p.SEARCH, lambda **kw: self.fail("unexpected dispatch"), **args)
        self.assertFalse(trial.trace)

    def test_evidence(self):
        trial, _ = self.exercise(2, False, dict(pattern="A|B"))
        read = p.loop.read
        for file, key, value in [("reply-01.json", "id", "wrong"), ("reply-02.json", "done", False),
                                 ("request-02.json", "messages", [])]:
            def changed(path):
                record = read(path)
                if path.name == file:
                    record[key] = value
                return record
            with patch.object(p.loop, "read", changed), self.assertRaises((p.live.ProbeError, ValueError)):
                p.assess(trial)
        trial.trace[0]["args"]["pattern"] = "other"
        with self.assertRaises(p.live.ProbeError):
            p.assess(trial)


if __name__ == "__main__":
    unittest.main()
