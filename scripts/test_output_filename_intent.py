"""Plan definition instructions and requested deliverables have separate roles."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.plan_quality import _PLAN_DEFINITION_RE, _profile_request, review_plan_quality_tool


class OutputIntent(unittest.TestCase):
    def test_definition_only(self):
        for text in ("使用 json_value 写 plan.json", "用json_value写入plan.json",
                     "plan.json 用 json_value 写入，顶层 name", "创建包；`plan.json`用`json_value`写入",
                     '使用 "json_value" 写入 “plan.json”'):
            with self.subTest(text=text):
                profile = _profile_request(text, "", "")
                self.assertEqual(profile["output_filename"], "")
                self.assertFalse(profile["needs_output"])
                self.assertEqual(profile["request_text"], text)

    def test_real_filename(self):
        for name in ("myplan.json", "plan.json.bak", "plan.jsonl"):
            for text in (f"用 json_value 写入 {name}", f"{name} 用 json_value 写入"):
                with self.subTest(text=text):
                    self.assertIsNone(_PLAN_DEFINITION_RE.search(text))
        for text, filename in [
            ("导出 plan.json 用 json_value 写入", "plan.json"),
            ("导出 plan.json；用 json_value 写 plan.json", "plan.json"),
            ("myplan.json 用 json_value 写入", "myplan.json"),
            ("导出 report.csv；文件名为 plan.json；使用 json_value 写 plan.json", "plan.json"),
            ("使用 json_value 写 plan.json，导出 data.json", "data.json"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(_profile_request(text, "", "")["output_filename"], filename)
        profile = _profile_request("文件名为 report.csv；用 json_value 写 plan.json", "", "output/plan.json")
        self.assertEqual(profile["output_filename"], "plan.json")
        self.assertTrue(_profile_request("导出结果；用 json_value 写 plan.json", "", "")["needs_output"])

    def test_explicit_filename_and_review_feedback(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "plan.json"
            name = "月度 报表（确认）.txt"
            (root / "input.txt").write_text("合计", encoding="utf8")
            steps = [
                dict(action="read", type="text", path="input.txt", output={"as": "total"}, description="读取合计"),
                dict(action="write", type="text", path=name, value="{{total}}", description="写出合计"),
            ]
            path.write_text(json.dumps(dict(name="demo", automation_type="browser", steps=steps)), encoding="utf8")

            def review(output):
                return review_plan_quality_tool(root, plan_path=path, user_request="写出合计到 " + name,
                                                planned_output_path=output)

            self.assertTrue(review(name)["ok"])
            original = path.read_bytes()
            annotated = review(f"{name}（写入当前 plan 包 output/text/{name}）")
            self.assertFalse(annotated["ok"])
            self.assertEqual(annotated["next_action"], "fix_plan")
            self.assertIn(name + "）", [i["evidence"] for i in annotated["issues"]])
            corrected = review(name)
            self.assertTrue(corrected["ok"])
            self.assertEqual(annotated["plan_signature"], corrected["plan_signature"])
            self.assertEqual(path.read_bytes(), original)
            for invalid in (name + "（包内）", "错误.txt"):
                result = review(invalid)
                self.assertFalse(result["ok"])
                issue = next(i for i in result["issues"] if i["code"] == "missing_requested_output_filename")
                self.assertEqual(issue["evidence"], invalid)
            external = review(str(root / name))
            self.assertEqual(external["next_action"], "run_plan_then_export_local_file")
            self.assertIn("requires_export_local_file_after_run", [i["code"] for i in external["issues"]])

    def test_review(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "plans/accounts/plan.json"
            path.parent.mkdir(parents=True)
            steps = [
                dict(action="open_browser", name="main", description="打开浏览器"),
                dict(action="navigate", type="goto", browser="main", url="http://127.0.0.1/accounts",
                     description="进入账户页"),
                dict(action="element", type="fill", browser="main", selector="#account", value="active",
                     description="填写账户筛选"),
                dict(action="extract", type="text", browser="main", selector="#summary",
                     output={"as": "total"}, description="提取合计"),
            ]
            for output in ("total.txt", "wrong.txt", None):
                write = [dict(action="write", type="text", path=output, value="{{total}}",
                              description="写出合计")] if output else []
                path.write_text(json.dumps(dict(name="accounts", automation_type="browser", steps=steps + write)),
                                encoding="utf8")
                for instruction in ("使用 json_value 写 plan.json", "plan.json 用 json_value 写入"):
                    with self.subTest(output=output, instruction=instruction):
                        request = "在 http://127.0.0.1/accounts 将 Account 筛选为 active，提取页面合计原文到 total.txt。"
                        result = review_plan_quality_tool(root, plan_path=path, user_request=request + instruction,
                                                          evidence_summary="inspect_web_page http://127.0.0.1/accounts")
                        if output == "total.txt":
                            self.assertTrue(result["ok"], result["issues"])
                        else:
                            errors = {issue["code"]: issue["evidence"] for issue in result["issues"]}
                            self.assertEqual(errors["missing_requested_output_filename"], "total.txt")
                            if not output:
                                self.assertIn("missing_output_artifact", errors)


if __name__ == "__main__":
    unittest.main()
