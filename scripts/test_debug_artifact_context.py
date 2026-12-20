"""Exercise the production artifact tool and terminal context without a model."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.langgraph_tools import build_langchain_tools
from ai_automate_contro.ai.terminal_context import context_update_from_tool_result, merge_terminal_context


class DebugArtifact(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.original = root / "plan.json"
        self.workspace = root / "output/debug/test"
        self.plan = self.workspace / "injected-plan/plan.json"
        self.duplicate = self.plan.parent / "injected-plan/plan.json"
        self.run = dict(plan_path=str(self.plan), output_dir=str(self.plan.parent / "output/run"))
        self.tool = next(t for t in build_langchain_tools(root) if t.name == "read_output_artifact")
        self.write(self.original, "original")
        self.write(self.plan, "copy")

    def write(self, path, text):
        folder = path.parent / "output/text"
        folder.mkdir(parents=True)
        path.write_text("{}", encoding="utf8")
        (folder / "total.txt").write_text(text, encoding="utf8")

    def read(self, path, relative="text/total.txt"):
        return json.loads(self.tool.invoke(dict(plan_path=str(path), relative_path=relative)))

    def test_switch_from_original(self):
        state = {"current_plan_path": str(self.original)}
        args = dict(workspace=str(self.workspace))
        update = context_update_from_tool_result("run_debug_plan", args, dict(ok=True, result=self.run))
        state = merge_terminal_context(state, update)
        self.assertEqual(state["current_plan_path"], str(self.plan))
        self.assertEqual(state["latest_output_dir"], self.run["output_dir"])
        self.assertEqual(state["current_debug_workspace"], str(self.workspace))
        failed = context_update_from_tool_result("run_debug_plan", args, dict(ok=False, result=self.run))
        self.assertNotIn("current_plan_path", failed)

    def test_failed_read_preserves_context(self):
        args = dict(plan_path=str(self.duplicate), relative_path="text/total.txt")
        failed = self.read(self.duplicate)
        self.assertFalse(failed["ok"])
        self.assertEqual(context_update_from_tool_result("read_output_artifact", args, failed), {})

    def test_retry_with_returned_path(self):
        failed = self.read(self.duplicate.as_posix())
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_type"], "FileNotFoundError")
        self.assertIn(str(self.duplicate.parent / "output/text/total.txt"), failed["error"])
        self.assertIn("result.plan_path", failed["next_action"])
        self.assertIn("validate_debug_plan", failed["next_action"])
        self.assertEqual(self.read(self.run["plan_path"])["content"], "copy")

    def test_no_redirect(self):
        self.assertEqual(self.read(self.original)["content"], "original")
        self.assertNotIn("next_action", self.read(self.plan, "missing.txt"))
        self.assertEqual(self.read(self.duplicate.parent)["content"], "copy")
        outside = self.read(self.duplicate, "../plan.json")
        self.assertEqual(outside["error_type"], "ValueError")
        self.assertNotIn("next_action", outside)
        self.write(self.duplicate, "nested")
        self.assertEqual(self.read(self.duplicate)["content"], "nested")
        missing = self.read(self.duplicate, "text/missing.txt")
        self.assertFalse(missing["ok"])
        self.assertNotIn("next_action", missing)


if __name__ == "__main__":
    unittest.main()
