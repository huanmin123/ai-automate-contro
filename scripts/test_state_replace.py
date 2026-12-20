"""Check atomic run-state publication independently of business actions."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.engine.state import RunStateWriter


def denied(code=5):
    error = PermissionError("denied")
    error.winerror = code
    return error


class StateReplace(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.writer = RunStateWriter(root, run_name="state", plan_path=None)
        self.path = self.writer.state_path
        self.old = self.path.read_bytes()
        self.sleep = self.enterContext(patch("time.sleep"))

    def test_last_attempt_succeeds(self):
        replace = Path.replace
        attempts = []

        def transient(source, target):
            self.assertEqual(self.path.read_bytes(), self.old)
            attempts.append((source, target))
            if len(attempts) < 6:
                raise denied()
            return replace(source, target)

        with patch.object(sys, "platform", "win32"), patch.object(Path, "replace", transient):
            self.writer.mark_started()
        self.assertEqual(attempts, [(attempts[0][0], self.path)] * 6)
        self.assertFalse(attempts[0][0].exists())
        self.assertEqual(self.sleep.call_args_list, [call(t) for t in (.01, .02, .04, .08, .16)])
        self.assertEqual(json.loads(self.path.read_bytes()), self.writer.snapshot())

    def test_persistent_denial(self):
        errors = [denied() for _ in range(6)]
        with patch.object(sys, "platform", "win32"), patch.object(Path, "replace", side_effect=errors):
            with self.assertRaises(PermissionError) as raised:
                self.writer.mark_started()
        self.assertIs(raised.exception, errors[-1])
        self.assertEqual(self.sleep.call_count, 5)
        self.assertEqual(self.path.read_bytes(), self.old)
        temporary, = self.path.parent.glob(".state.json.*.tmp")
        self.assertEqual(json.loads(temporary.read_bytes()), self.writer.snapshot())

    def test_immediate_failure(self):
        for platform, error in [("win32", denied(32)), ("linux", denied()), ("win32", OSError("IO"))]:
            with self.subTest(platform=platform, error=error), patch.object(sys, "platform", platform):
                with patch.object(Path, "replace", side_effect=error) as replace:
                    with self.assertRaises(OSError) as raised:
                        self.writer.mark_started()
                    self.assertIs(raised.exception, error)
                    replace.assert_called_once()
        self.sleep.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing")
    def test_open_reader(self):
        replace = Path.replace
        attempts = []

        def observed(source, target):
            attempts.append((source, target))
            try:
                return replace(source, target)
            except PermissionError as error:
                self.assertEqual(error.winerror, 5)
                raise

        with self.path.open("rb") as reader, patch.object(Path, "replace", observed):
            self.sleep.side_effect = lambda delay: reader.close()
            self.writer.mark_started()
        self.sleep.assert_called_once_with(.01)
        self.assertEqual(attempts, [(attempts[0][0], self.path)] * 2)
        self.assertEqual(json.loads(self.path.read_bytes()), self.writer.snapshot())


if __name__ == "__main__":
    unittest.main()
