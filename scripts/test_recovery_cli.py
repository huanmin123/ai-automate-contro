"""Offline recovery CLI against a temporary project journal."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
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
