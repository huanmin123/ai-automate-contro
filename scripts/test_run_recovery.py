"""Offline contract tests for durable plan reservations."""
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_automate_contro.ai.run_recovery import RunBlocked, RunJournal


def _hold_until_crash(root, request, ready, release):
    with RunJournal(root).reserve(**request):
        ready.set()
        if not release.wait(30):
            raise TimeoutError("Parent did not release reservation")
        os._exit(23)


class RunRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "项目 #1"
        self.journal = RunJournal(self.root)
        self.source = self.root / "original" / "plan.json"

    def request(self, name, **changes):
        return dict(run_id=name, source=self.source, entry=self.source, signature="original",
                    output_dir=self.root / "output" / name, thread_id="thread",
                    turn_id=name, call_id=name) | changes

    def assert_blocked(self, request):
        with self.assertRaises(RunBlocked), self.journal.reserve(**request):
            self.fail("Blocked reservation entered execution")

    def test_process_lease_and_durable_crash(self):
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        first = self.request("first")
        child = ctx.Process(target=_hold_until_crash, args=(self.root, first, ready, release))
        changed = self.request("debug", entry=self.root / "debug" / "plan.json",
                               signature="changed", thread_id="other")
        child.start()
        try:
            self.assertTrue(ready.wait(15))
            record = self.journal.get("first")
            for key, value in first.items():
                self.assertEqual(record[key], str(value.resolve()) if isinstance(value, Path) else value)
            self.assertEqual(record["status"], "running")
            self.assertTrue(record["started_at"])
            self.assertIsNone(record["finished_at"])
            self.assert_blocked(changed)
            other = self.root / "other" / "plan.json"
            with self.journal.reserve(**self.request("other", source=other, entry=other)) as run:
                run.completed()
            with self.assertRaises(RunBlocked):
                self.journal.reconcile("first", "no_effect", "checked")
        finally:
            release.set()
            child.join(15)
        self.assertEqual(child.exitcode, 23)
        self.journal = RunJournal(self.root)
        self.assertEqual(self.journal.pending(), [record])
        self.assert_blocked(changed)
        result = self.journal.reconcile("first", "compensated", "refund 123")
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["decision"], "compensated")
        self.assertEqual(result["evidence"], "refund 123")
        self.assertTrue(result["reconciled_at"])
        with self.journal.reserve(**changed) as run:
            run.completed()
        self.assertEqual(self.journal.pending(), [])

    def test_stale_reconciliation_cannot_release_new_reservation(self):
        with self.journal.reserve(**self.request("old")):
            pass
        self.assertEqual(self.journal.get("old")["status"], "unknown")
        for decision, evidence in [("effective", "checked"), ("no_effect", " ")]:
            with self.assertRaises(ValueError):
                self.journal.reconcile("old", decision, evidence)
        self.assert_blocked(self.request("new"))
        old = self.journal.reconcile("old", "no_effect", "checked")
        self.assert_blocked(self.request("replay", call_id="old"))
        with self.journal.reserve(**self.request("new")):
            pass
        self.assertEqual(self.journal.reconcile("old", "no_effect", "checked"), old)
        for decision, evidence in [("compensated", "checked"), ("no_effect", "different")]:
            with self.assertRaises(RunBlocked):
                self.journal.reconcile("old", decision, evidence)
        self.assertEqual(self.journal.pending(), [self.journal.get("new")])
        self.assert_blocked(self.request("third"))

    def test_exception_overrides_completion(self):
        with self.assertRaisesRegex(OSError, "interrupted"):
            with self.journal.reserve(**self.request("failed")) as run:
                run.completed()
                raise OSError("interrupted")
        failed = self.journal.get("failed")
        self.assertEqual(failed["status"], "unknown")
        self.assertTrue(failed["finished_at"])
        self.assert_blocked(self.request("next"))

    def test_terminal_status_and_permanent_replay_guard(self):
        for status in ("completed", "not_started"):
            with self.journal.reserve(**self.request(status)) as run:
                getattr(run, status)()
            self.assertEqual(self.journal.get(status)["status"], status)
            with self.assertRaises(RunBlocked):
                self.journal.reconcile(status, "no_effect", "checked")
            self.assert_blocked(self.request("fresh", call_id=status))
            self.assert_blocked(self.request(status, call_id="fresh"))
        with self.journal.reserve(**self.request("fresh", thread_id="other", call_id="completed")) as run:
            run.completed()
        self.assertEqual(self.journal.pending(), [])

    def test_lost_ledger_is_not_initialized_again(self):
        for mode in ("missing", "empty", "other"):
            with self.subTest(mode=mode):
                root = self.root / mode
                journal = RunJournal(root)
                with journal.reserve(**self.request("first")):
                    pass
                backup = journal.path.with_suffix(".bak")
                journal.path.rename(backup)
                if mode == "empty":
                    journal.path.touch()
                elif mode == "other":
                    db = sqlite3.connect(journal.path)
                    try:
                        db.execute("CREATE TABLE other(x)")
                    finally:
                        db.close()
                with self.assertRaises(sqlite3.DatabaseError), RunJournal(root).reserve(**self.request("next")):
                    self.fail("Missing ledger allowed execution")
                if mode == "missing":
                    self.assertFalse(journal.path.exists())
                    backup.rename(journal.path)
                    self.assertEqual(RunJournal(root).get("first")["status"], "unknown")

    def test_corrupt_ledger_prevents_entry(self):
        root = self.root / "corrupt"
        directory = root / ".keygen"
        directory.mkdir(parents=True)
        (directory / "ai-runs.sqlite").write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.DatabaseError), RunJournal(root).reserve(**self.request("bad")):
            self.fail("Corrupt ledger allowed execution")


if __name__ == "__main__":
    unittest.main()
