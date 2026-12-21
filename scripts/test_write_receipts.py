"""Exercise run_plan write receipts with real isolated execution and read-back."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from ai_automate_contro.ai import terminal_tools as tools
from ai_automate_contro.ai import plan_tools
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace
from ai_automate_contro.engine.actions import files
from ai_automate_contro.plans.loader import load_plan


def item(path, append=False):
    return dict(type=path.split("/")[0], relative_path=path, append=append)


class Receipts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.entry = self.root / "plans/demo/plan.json"
        self.entry.parent.mkdir(parents=True)
        self.write = dict(action="write", type="text", path="a.txt", value="new")

    def execute(self, *steps, plan=None):
        document = plan or dict(name="demo", automation_type="browser", steps=steps)
        self.entry.write_text(json.dumps(document), encoding="utf8")
        return tools.run_plan_tool(self.root, self.entry, _run_event_handler=lambda event: None,
                                   _manual_confirmation_handler=lambda prompt: False)

    def test_partition_paths_and_direct_read(self):
        paths = ["note.txt", "daily/note.txt", "text/daily/log.txt", "json/note.txt"]
        result = self.execute(*(dict(self.write, path=name, value=name) for name in paths))
        self.assertTrue(result["ok"], result)
        expected = ["text/note.txt", "text/daily/note.txt", "text/daily/log.txt", "text/json/note.txt"]
        receipts = result["write_receipts"]["items"]
        self.assertEqual(receipts, [item(path) for path in expected])
        for receipt, value in zip(receipts, paths, strict=True):
            path = receipt["relative_path"]
            actual = self.entry.parent / "output" / path
            self.assertEqual(actual.read_text(encoding="utf8"), value)
            artifact = tools.read_output_artifact_tool(self.entry, path)
            self.assertEqual(Path(artifact["path"]), actual)
            self.assertNotIn("path_resolution", artifact)
            self.assertTrue(artifact["content_complete"])
            self.assertEqual(artifact["content"], value)

    def test_rejected_partition_paths(self):
        for path in ("output/text/a.txt", "../json/a.txt", "text/../a.txt"):
            with self.subTest(path=path):
                result = self.execute(dict(self.write, path=path))
                self.assertFalse(result["ok"])
                self.assertIn("output", result["error"])
                self.assertEqual(result["write_receipts"]["items"], [])
                self.assertFalse(list(self.entry.parent.rglob("a.txt")))

    def test_samples(self):
        for name, expected in [
            ("file-io", [item("text/message.txt"), item("text/message.txt", True), item("json/message.json")]),
            ("write-csv", [item("csv/accounts.csv"), item("json/loaded-rows.json")]),
            ("write-excel", [item("excel/accounts.xlsx"), item("json/loaded-rows.json")]),
        ]:
            with self.subTest(name=name):
                response = self.execute(plan=load_plan(ROOT / "test-plans/basic" / name / "plan.json"))
                self.assertTrue(response["ok"], response)
                self.assertEqual(response["write_receipts"], dict(items=expected, truncated=False))
                result = response["result"]
                saved = Path(result["output_dir"]) / "result.json"
                self.assertEqual(json.loads(saved.read_text(encoding="utf8")), result)
                for receipt in expected:
                    artifact = tools.read_output_artifact_tool(self.entry, receipt["relative_path"])
                    self.assertTrue(artifact["ok"])
                    if receipt["type"] == "excel":
                        self.assertIsNone(artifact["content"])
                    else:
                        self.assertTrue(artifact["content_complete"])

    def test_child_plan(self):
        child = self.entry.parent / "sub-plans/save-plan.json"
        child.parent.mkdir()
        child.write_text(json.dumps(dict(steps=[dict(action="write", type="variables", path="v.json")])),
                         encoding="utf8")
        result = self.execute(dict(action="run_sub_plan", path="sub-plans/save-plan.json"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["write_receipts"]["items"], [item("variables/v.json")])

    def page_steps(self):
        page = self.entry.parent / "page.html"
        page.write_text('<meta charset="utf-8"><div id="result">等待查询</div>'
                        '<div id="blank"></div><pre id="lines">A\n B</pre>', encoding="utf8")
        return [dict(action="open_browser", name="main", headed=False, use_profile=False),
                dict(action="navigate", type="goto", browser="main", url=page.as_uri())]

    def test_adjacent_text_only(self):
        capture = dict(action="extract", type="text", selector="#result", browser="main", output={"as": "value"})
        export = dict(self.write, value="{{value}}")
        result = self.execute(*self.page_steps(),
                              capture, export, export,
                              capture, dict(export, value="等待查询"),
                              capture, dict(export, value="等待查询 "),
                              capture, dict(export, append=True),
                              dict(capture, selector="#blank"), export,
                              dict(capture, selector="#lines"), dict(export, value="A\n B"),
                              dict(capture, selector="#lines"), dict(export, value="A\r\n B"),
                              dict(capture, type="count"), export)
        self.assertTrue(result["ok"], result)
        key = "matches_previous_text_extract"
        receipts = result["write_receipts"]["items"]
        expected = [True, None, True, False, None, True, True, False, None]
        self.assertEqual(len(receipts), len(expected))
        for index, (receipt, match) in enumerate(zip(receipts, expected)):
            wanted = item("text/a.txt", append=index == 4)
            if match is not None:
                wanted[key] = match
            self.assertEqual(receipt, wanted)
        self.assertNotIn("等待查询", json.dumps(result["write_receipts"], ensure_ascii=False))
        self.assertNotIn(key, (Path(result["result"]["output_dir"]) / "result.json").read_text(encoding="utf8"))

    def test_nested_and_failed_extraction_sequence(self):
        child = self.entry.parent / "sub-plans/read-plan.json"
        child.parent.mkdir()
        capture = dict(action="extract", type="text", selector="#result", browser="main", output={"as": "value"})
        export = dict(self.write, value="{{value}}")
        child.write_text(json.dumps(dict(steps=[export, capture, export, capture])), encoding="utf8")
        result = self.execute(*self.page_steps(), capture,
                              dict(action="run_sub_plan", path="sub-plans/read-plan.json"), export,
                              capture, dict(export, path="a.txt/fail.txt"))
        self.assertFalse(result["ok"])
        self.assertIn("a.txt", result["error"])
        self.assertEqual(result["latest_state"]["state"]["current_step"]["action"], "write")
        plain = item("text/a.txt")
        self.assertEqual(result["write_receipts"]["items"],
                         [plain, dict(plain, matches_previous_text_extract=True), plain])
        self.assertEqual(self.execute(self.write)["write_receipts"]["items"], [plain])

    def test_iteration_boundaries_and_partial_failure(self):
        capture = dict(action="extract", type="text", selector="#result", browser="main", output={"as": "value"})
        export = dict(self.write, value="{{value}}")
        repeated = dict(action="foreach", items=[1, 2], steps=[self.write, capture, export, capture])
        response = self.execute(*self.page_steps(), repeated, export, capture,
                                dict(export, path="a.txt/child.txt"))
        self.assertFalse(response["ok"])
        plain = item("text/a.txt")
        matched = dict(plain, matches_previous_text_extract=True)
        self.assertEqual(response["write_receipts"]["items"], [plain, matched, plain, matched, plain])

    def test_text_receipts_limit_and_debug_copy(self):
        capture = dict(action="extract", type="text", selector="#result", browser="main", output={"as": "value"})
        export = dict(self.write, value="{{value}}")
        response = self.execute(*self.page_steps(), *([capture, export] * 21))
        self.assertTrue(response["ok"], response)
        matched = dict(item("text/a.txt"), matches_previous_text_extract=True)
        self.assertEqual(response["write_receipts"], {"items": [matched] * 20, "truncated": True})
        workspace = create_debug_workspace(self.entry, self.root)
        debug = tools.run_debug_plan_tool(self.root, workspace=workspace.root)
        self.assertTrue(debug["ok"], debug)
        self.assertNotIn("write_receipts", debug)

    def test_failed_execution_keeps_original_error_with_bad_state(self):
        original = plan_tools.execute_plan
        fail = dict(action="read", type="json", path="missing.json", output={"as": "value"})

        def corrupt_after_execution(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            finally:
                path = kwargs["output_dir"] / "state.json"
                state = json.loads(path.read_bytes())
                self.assertEqual(state["status"], "failed")
                path.write_text(json.dumps(state)[:-1] + ',"status":"passed"}', encoding="utf8")

        with patch.object(plan_tools, "execute_plan", corrupt_after_execution):
            response = self.execute(self.write, fail)
        self.assertFalse(response["ok"])
        self.assertIn("missing.json", response["error"])
        self.assertEqual(response["write_receipts"]["items"], [item("text/a.txt")])
        latest = response["latest_state"]
        self.assertFalse(latest["ok"])
        self.assertIsNone(latest["state"])
        self.assertIn("重复字段", latest["error"])
        directory = Path(latest["output_dir"])
        self.assertTrue(directory.name.endswith("-" + response["run_id"]))
        self.assertEqual(plan_tools._current_run_state(None, self.entry, "demo"),
                         dict(ok=True, state=None, output_dir=""))
        missing = plan_tools._current_run_state(self.entry.parent, self.entry, "demo")
        self.assertFalse(missing["ok"])
        self.assertIsNone(missing["state"])
        self.assertIn("state.json", missing["error"])

    def test_failure_and_stale_file(self):
        self.assertTrue(self.execute(self.write)["ok"])
        fail = dict(action="read", type="json", path="missing.json", output={"as": "value"})
        with files.observe_writes(self.fail):
            response = self.execute(dict(self.write, append=True), fail)
            self.assertFalse(response["ok"])
            self.assertIn("missing.json", response["error"])
            self.assertEqual(response["write_receipts"]["items"], [item("text/a.txt", True)])
            self.assertEqual(files._write_observer.get(), self.fail)
        self.assertIsNone(files._write_observer.get())
        self.assertEqual(self.execute(fail)["write_receipts"], dict(items=[], truncated=False))
        self.assertEqual(tools.read_output_artifact_tool(self.entry, "text/a.txt")["content"], "newnew")

    def test_stop_and_failed_write(self):
        response = self.execute(self.write, dict(action="manual_confirm"), self.write)
        self.assertFalse(response["ok"])
        self.assertEqual(response["write_receipts"]["items"], [item("text/a.txt")])
        response = self.execute(dict(self.write, path="a.txt/child.txt"))
        self.assertFalse(response["ok"])
        self.assertEqual(response["write_receipts"]["items"], [])

    def test_limit(self):
        for count in (20, 21):
            response = self.execute(*(dict(self.write, path=f"{i}.txt") for i in range(count)))
            self.assertTrue(response["ok"], response)
            expected = [item(f"text/{i}.txt") for i in range(20)]
            self.assertEqual(response["write_receipts"], dict(items=expected, truncated=count > 20))

    def test_debug_copy(self):
        self.assertTrue(self.execute(self.write)["ok"])
        workspace = create_debug_workspace(self.entry, self.root)
        response = tools.run_debug_plan_tool(self.root, workspace=workspace.root)
        self.assertTrue(response["ok"], response)
        self.assertNotIn("write_receipts", response)


if __name__ == "__main__":
    unittest.main()
