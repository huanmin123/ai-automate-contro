"""Offline recovery CLI against a temporary project journal."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.app.cli import run_cli


class RecoveryCliTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.journal = RunJournal(self.root)
        source = self.root / "plan.json"
        with self.journal.reserve(run_id="r1", source=source, entry=source, signature="sig",
                                  output_dir=self.root / "output", thread_id="thread",
                                  turn_id="turn", call_id="call"):
            pass

    def invoke(self, *args, ok=True):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = run_cli(self.root, ["ai", "recovery", *args])
        self.assertEqual(stderr.getvalue(), "")
        result = json.loads(stdout.getvalue())
        self.assertEqual(code == 0, ok, result)
        self.assertIs(result["ok"], ok)
        if not ok:
            self.assertTrue(result["error"])
        return result

    def test_list_show_and_reconcile(self):
        record = self.journal.get("r1")
        self.assertEqual(self.invoke("list")["runs"], [record])
        self.assertEqual(self.invoke("show", "r1")["run"], record)
        args = ("resolve", "r1", "--decision", "compensated", "--evidence", "退款 #42")
        resolved = self.invoke(*args)["run"]
        self.assertEqual(resolved["decision"], "compensated")
        self.assertEqual(resolved["evidence"], "退款 #42")
        self.assertEqual(self.invoke("list")["runs"], [])
        self.assertEqual(self.invoke(*args)["run"], resolved)
        conflict = self.invoke(*args[:-1], "其他依据", ok=False)
        self.assertIn("核实内容冲突", conflict["error"])
        self.assertEqual(self.invoke("show", "r1")["run"], resolved)

    def test_show_does_not_initialize_project(self):
        self.root = self.root / "uninitialized"
        error = self.invoke("show", "missing", ok=False)
        self.assertEqual(error["error_type"], "OperationalError")
        self.assertFalse(self.root.exists())

    def test_list_does_not_initialize_project(self):
        self.root = self.root / "uninitialized"
        self.invoke("list", ok=False)
        self.assertFalse(self.root.exists())
        folder = self.root / ".keygen"
        (folder / "run-leases").mkdir(parents=True)
        self.invoke("list", ok=False)
        self.assertEqual(list(folder.iterdir()), [folder / "run-leases"])

    def test_list_invalid_database(self):
        base = self.root
        for kind in ("bad", "missing_id"):
            with self.subTest(kind=kind):
                self.root = base / kind
                path = self.root / ".keygen/ai-runs.sqlite"
                path.parent.mkdir(parents=True)
                if kind == "bad":
                    path.write_bytes(b"invalid database")
                else:
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("CREATE TABLE runs(status TEXT, decision TEXT)")
                before = path.read_bytes()
                self.invoke("list", ok=False)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_list_existing_journal_without_leases(self):
        expected = self.journal.pending()
        self.root = self.root / "inspection"
        path = self.root / ".keygen/ai-runs.sqlite"
        path.parent.mkdir(parents=True)
        before = self.journal.path.read_bytes()
        path.write_bytes(before)
        self.assertEqual(self.invoke("list")["runs"], expected)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(path.read_bytes(), before)

    def reserve(self, name="demo", run_id="r2"):
        source = self.root / name / "plan.json"
        entry = source.parent / "output/debug/injected-plan/plan.json"
        directory = entry.parent / "output" / ("test-" + run_id)
        directory.mkdir(parents=True)
        self.snapshot = dict(plan_path=str(entry.resolve()), output_dir=str(directory.resolve()),
                             run_name="test", status="passed")
        self.state = directory / "state.json"
        self.result = directory / "result.json"
        return self.journal.reserve(run_id=run_id, source=source, entry=entry, signature="sig",
                                    output_dir=directory, thread_id="thread", turn_id="turn", call_id=run_id)

    def test_read_during_execution_and_after_interruption(self):
        with self.reserve():
            self.state.write_text(json.dumps(dict(self.snapshot, status="waiting")), encoding="utf8")
            show = self.invoke("show", "r2")
            self.assertEqual(show["run"]["status"], "running")
            snapshot = show["local_evidence"]
            self.assertEqual(snapshot["state"]["data"]["status"], "waiting")
            self.assertEqual(snapshot["result"]["error_type"], "FileNotFoundError")
            self.result.write_text(json.dumps(dict(self.snapshot, run_name="other")), encoding="utf8")
            self.assertEqual(self.invoke("show", "r2")["local_evidence"]["differences"], ["run_name", "status"])
            for path in (self.state, self.result):
                path.write_text(json.dumps(self.snapshot), encoding="utf8")
        before = self.journal.pending()
        show = self.invoke("show", "r2")
        self.assertEqual(show["run"]["status"], "unknown")
        self.assertIsNone(show["run"]["decision"])
        snapshot = show["local_evidence"]
        self.assertEqual(snapshot["differences"], [])
        self.assertIn("独立核实", snapshot["notice"])
        for key in ("state", "result"):
            self.assertEqual(snapshot[key]["data"], self.snapshot)
        self.assertEqual(before, self.journal.pending())

    def test_bad_file_does_not_hide_other_evidence(self):
        with self.reserve():
            self.result.write_text(json.dumps(self.snapshot), encoding="utf8")
        for bad in ("{", "[]", '{"status":"passed","status":"passed"}', '{"status":NaN}',
                    json.dumps(dict(self.snapshot, plan_path=str(self.root / "plan.json"))),
                    json.dumps(dict(self.snapshot, output_dir="other")), json.dumps(dict(self.snapshot, status="ok")),
                    json.dumps(dict(self.snapshot, run_name=" "))):
            with self.subTest(bad=bad):
                self.state.write_text(bad, encoding="utf8")
                evidence = self.invoke("show", "r2")["local_evidence"]
                self.assertTrue(evidence["state"]["error"])
                self.assertNotIn("data", evidence["state"])
                self.assertEqual(evidence["result"]["data"], self.snapshot)
        self.state.write_text(json.dumps(self.snapshot), encoding="utf8")
        self.result.write_text(json.dumps(dict(self.snapshot, status="running")), encoding="utf8")
        evidence = self.invoke("show", "r2")["local_evidence"]
        self.assertIn("error", evidence["result"])
        self.assertEqual(evidence["state"]["data"], self.snapshot)

    def test_invalid_json_values_do_not_break_cli_output(self):
        with self.reserve():
            self.result.write_text(json.dumps(self.snapshot), encoding="utf8")
        prefix = json.dumps(self.snapshot)[:-1]
        for tail in ('"extra":1e999', '"extra":"\\ud800"', '"extra":NaN', '"status":"passed"'):
            with self.subTest(tail=tail):
                self.state.write_bytes((prefix + "," + tail + "}").encode())
                show = self.invoke("show", "r2")
                json.dumps(show, ensure_ascii=False, allow_nan=False).encode("utf8")
                evidence = show["local_evidence"]
                self.assertIn("error", evidence["state"])
                self.assertEqual(evidence["result"]["data"], self.snapshot)
                self.assertEqual(show["run"]["status"], "unknown")

    def test_misdirected_files_and_wrong_directory(self):
        invalid = self.invoke("show", "r1")["local_evidence"]
        self.assertEqual(invalid["result"]["error_type"], "ValueError")
        with self.reserve():
            self.state.write_text(json.dumps(self.snapshot), encoding="utf8")
            try:
                self.result.symlink_to(self.state)
            except NotImplementedError:
                self.skipTest("symlink unavailable")
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("symlink privilege unavailable")
                raise
        evidence = self.invoke("show", "r2")["local_evidence"]
        self.assertEqual(evidence["result"]["error_type"], "ValueError")
        self.assertEqual(evidence["state"]["data"], self.snapshot)

    def test_parent_options_and_message_text(self):
        for opts in (["--thread", "demo"], ["--service=default"]):
            with self.subTest(opts=opts):
                stdout, stderr = StringIO(), StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = run_cli(self.root, ["ai", *opts, "recovery", "resolve", "r1", "--decision", "no_effect"])
                self.assertNotEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")
                self.assertIn("--evidence", json.loads(stdout.getvalue())["error"])
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = run_cli(self.root, ["ai", "ask", "--message", "recovery", "--invalid"])
        self.assertNotEqual(code, 0)
        self.assertTrue(stderr.getvalue())
        self.assertFalse(stdout.getvalue())

    def test_invalid_requests_preserve_pending(self):
        record = self.journal.get("r1")
        self.assertEqual(self.invoke("show", "missing", ok=False)["error"], "'missing'")
        self.invoke(ok=False)
        self.invoke("resolve", "r1", "--decision", "unknown", "--evidence", "x", ok=False)
        args = ("resolve", "r1", "--decision", "no_effect")
        self.invoke(*args, ok=False)
        blank = self.invoke(*args, "--evidence", "  ", ok=False)
        self.assertIn("核实依据不能为空", blank["error"])
        self.assertEqual(self.journal.pending(), [record])
        self.invoke(*args, "--evidence", "流水无订单")
        self.assertEqual(self.journal.get("r1")["decision"], "no_effect")


if __name__ == "__main__":
    unittest.main()
