"""Offline checks for run_plan and run_debug_plan evidence ownership."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai import plan_tools, terminal_tools
from ai_automate_contro.ai.real_desktop_loop_self_check import _tool_output_dir
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace


class RunBinding(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.entry = self.root / "plans/demo/plan.json"
        self.entry.parent.mkdir(parents=True)
        self.write_step(self.entry, {"action": "print", "message": "offline"})
        self.enterContext(patch.object(plan_tools, "make_timestamp", return_value="20260101-010101"))

    def write_step(self, entry, step):
        plan = {"name": "demo", "automation_type": "browser", "steps": [step]}
        entry.write_text(json.dumps(plan), encoding="utf8")

    def check_run(self, response, entry, passed):
        self.assertEqual(response["ok"], passed, response)
        run_id = response["run_id"]
        self.assertEqual(UUID(run_id).version, 4)
        self.assertEqual(UUID(run_id).hex, run_id)
        evidence = response["result" if passed else "latest_state"]
        directory = Path(evidence["output_dir"])
        self.assertEqual(directory.parent, entry.parent / "output")
        self.assertTrue(directory.name.endswith("-" + run_id))
        self.assertEqual(_tool_output_dir(response), str(directory))
        state = json.loads((directory / "state.json").read_text(encoding="utf8"))
        self.assertEqual(state["plan_path"], str(entry))
        self.assertEqual(state["output_dir"], str(directory))
        self.assertEqual(state["status"], "passed" if passed else "failed")
        if not passed:
            self.assertTrue(evidence["ok"])
            self.assertEqual(evidence["state"], state)
            self.assertTrue(response["error"])
        return directory

    def check_same_second(self, entry, run):
        previous = self.check_run(run(), entry, True)
        future = time.time() + 3600
        for path in (previous / "state.json", previous):
            os.utime(path, (future, future))
        (entry.parent / "broken.json").write_text("{", encoding="utf8")
        self.write_step(entry, {"action": "read", "type": "json", "path": "broken.json",
                                "output": {"as": "data"}})
        current = self.check_run(run(), entry, False)
        self.assertNotEqual(previous, current)
        self.assertGreater(previous.stat().st_mtime, current.stat().st_mtime)

    def test_package_and_entry(self):
        for path in (self.entry.parent, self.entry):
            with self.subTest(path=path):
                self.write_step(self.entry, {"action": "print", "message": "offline"})
                self.check_same_second(self.entry, lambda: terminal_tools.run_plan_tool(self.root, path))

    def test_debug_copy(self):
        workspace = create_debug_workspace(self.entry, self.root)
        self.check_same_second(workspace.injected_plan_dir / "plan.json",
                               lambda: terminal_tools.run_debug_plan_tool(self.root, workspace=workspace.root))

    def test_validation_failure_after_success(self):
        old = terminal_tools.run_plan_tool(self.root, self.entry)
        previous = self.check_run(old, self.entry, True)
        self.write_step(self.entry, {"action": "invalid_action"})
        response = terminal_tools.run_plan_tool(self.root, self.entry)
        self.assertFalse(response["ok"])
        self.assertIn("校验失败", response["error"])
        self.assertNotEqual(response["run_id"], old["run_id"])
        self.assertEqual(response["latest_state"], {"ok": True, "output_dir": "", "state": None})
        self.assertEqual(_tool_output_dir(response), "")
        self.assertEqual(list(previous.parent.iterdir()), [previous])

    def test_unusable_state_preserves_execution_error(self):
        def fail(*args, output_dir, run_context_handler, **kwargs):
            output_dir.mkdir(parents=True)
            run_context_handler(output_dir, None)
            state = dict(output_dir=str(output_dir), plan_path=str(self.entry), run_name="demo", status="failed")
            if case != "missing":
                state[case] = "unrelated"
                content = "{" if case == "malformed" else json.dumps(state)
                (output_dir / "state.json").write_text(content, encoding="utf8")
            raise RuntimeError("original error")

        for case in ("missing", "malformed", "output_dir", "plan_path", "run_name", "status"):
            with self.subTest(case=case), patch.object(plan_tools, "execute_plan", side_effect=fail) as execute:
                response = terminal_tools.run_plan_tool(self.root, self.entry)
                self.assertFalse(response["ok"])
                self.assertEqual(response["error"], "original error")
                evidence = response["latest_state"]
                self.assertEqual(evidence["output_dir"], str(execute.call_args.kwargs["output_dir"]))
                self.assertEqual(_tool_output_dir(response), evidence["output_dir"])
                self.assertFalse(evidence["ok"])
                self.assertIsNone(evidence["state"])
                self.assertTrue(evidence["error"])


if __name__ == "__main__":
    unittest.main()
