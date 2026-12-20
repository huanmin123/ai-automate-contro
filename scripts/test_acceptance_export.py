"""Cross-check native JSON writes against loopback Chromium with offline SSE."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_acceptance_browser as browser
from ai_automate_contro.ai.acceptance_export import ExportEvidence, compare_export
from ai_automate_contro.ai.verification import propose
from ai_automate_contro.app.cli import run_cli


class AcceptanceExport(unittest.TestCase):
    send = browser.AcceptanceBrowser.send
    prepare = browser.AcceptanceBrowser.prepare
    ask = browser.AcceptanceBrowser.ask
    check_run = browser.AcceptanceBrowser.check_run

    def setUp(self):
        browser.AcceptanceBrowser.setUp(self)
        self.plan["steps"][0]["description"] = "启动账户验收浏览器"
        self.plan["steps"][1]["description"] = "打开本地账户明细页"
        self.html = """<table id="accounts"><tbody>
            <tr><td>甲</td><td>30</td></tr>
            <tr><td>乙</td><td>70</td></tr>
            </tbody></table><div id="total">total=100</div>"""
        self.spec["checks"][0]["text"] = "total=100"
        self.spec["export_check"] = dict(path="accounts.json", rows="#accounts tbody tr",
                                         id="td:first-child", amount="td:last-child",
                                         total="#total", prefix="total=")
        self.target = self.plan_path.parent / "output/json/accounts.json"
        self.data = dict(rows=[dict(id="乙", amount=70), dict(id="甲", amount=30)],
                         row_sum=100, total_text="total=100")
        self.plan["steps"].append(dict(action="write", type="json", path=self.target.name,
                                       value=self.data, indent=4, description="写出账户明细及汇总数据"))

    def cli(self, code):
        self.prepare()
        output = StringIO()
        with redirect_stdout(output):
            status = run_cli(self.root, ["ai", "ask", "--message", browser.TASK, "--json",
                                         "--acceptance-file", str(self.file)])
        self.assertEqual(status, code, output.getvalue())
        return json.loads(output.getvalue())

    def test_cli_reordered_rows_and_original_bytes(self):
        turn = self.cli(0)["acceptance"]
        self.assertEqual(turn["verdict"], "passed")
        report = json.loads(Path(turn["report_path"]).read_bytes())
        self.assertEqual(report["conditions"], self.spec)
        self.assertEqual(report["observed"]["export"], dict(
            rows=[dict(id="甲", amount="30"), dict(id="乙", amount="70")],
            complete=True, total_text="total=100"))
        self.assertEqual(report["observed"]["file"], self.data)
        self.assertEqual(self.target.read_text(encoding="utf8"), json.dumps(self.data, ensure_ascii=False, indent=4))
        self.assertEqual(report["evidence_sha256"]["json/accounts.json"], sha256(self.target.read_bytes()).hexdigest())

    def test_cli_swapped_amounts_same_sum(self):
        self.data["rows"][0]["amount"], self.data["rows"][1]["amount"] = 30, 70
        self.assertEqual(self.cli(1)["acceptance"]["verdict"], "product_defect")

    def test_missing_row(self):
        self.data["rows"].pop()
        self.data["row_sum"] = 70
        self.check_run("product_defect")

    def test_duplicate_page_id(self):
        self.html = self.html.replace("乙", "甲")
        self.check_run("product_defect")

    def test_stale_identical_file_beats_text_mismatch(self):
        self.plan["steps"].pop()
        self.target.parent.mkdir(parents=True)
        self.target.write_text(json.dumps(self.data, ensure_ascii=False, indent=4), encoding="utf8")
        self.spec["checks"][0]["text"] = "total=101"
        self.check_run("insufficient_evidence")

    def test_missing_page_preserves_verified_export(self):
        self.spec["page"] = "absent"
        self.data["rows"][0]["id"] = "export-only-sentinel"
        report = self.check_run("insufficient_evidence")
        self.assertIn("不存在页面：absent", report["reason"])
        result = json.loads((Path(report["output_dir"]) / "result.json").read_bytes())
        self.assertEqual(result["status"], "passed")
        self.assertEqual(report["evidence_sha256"]["json/accounts.json"], sha256(self.target.read_bytes()).hexdigest())
        self.assertEqual(report["observed"], {"file": self.data})
        self.assertNotIn("export-only-sentinel", json.dumps(self.sent))

    def test_variables_only(self):
        self.plan["steps"][-1] = dict(action="write", type="variables", path=self.target.name,
                                      description="仅导出变量快照")
        self.check_run("insufficient_evidence")
        self.assertTrue((self.target.parent.parent / "variables" / self.target.name).is_file())

    def test_identical_writes(self):
        self.plan["steps"].append(self.plan["steps"][-1].copy())
        self.check_run("insufficient_evidence")

    def test_hidden_amount(self):
        self.html = self.html.replace("<td>30", "<td hidden>30")
        self.check_run("insufficient_evidence")

    def test_ambiguous_amount(self):
        self.spec["export_check"]["amount"] = "td"
        self.check_run("insufficient_evidence")

    def test_same_cell(self):
        self.spec["export_check"]["id"] = "td:last-child"
        self.check_run("insufficient_evidence")

    def test_changed_bytes_invalidate_defect_at_turn_close(self):
        self.data["row_sum"] = 99
        original = self.agent._invoke_agent_text

        def tamper(*args):
            result = original(*args)
            report, = self.plan_path.parent.glob("output/*/acceptance.json")
            self.assertEqual(json.loads(report.read_bytes())["verdict"], "product_defect")
            self.target.write_bytes(self.target.read_bytes() + b" ")
            return result

        with patch.object(self.agent, "_invoke_agent_text", side_effect=tamper):
            response = self.ask()
        self.assertEqual(response["acceptance"]["verdict"], "insufficient_evidence")

    def test_invalid_path_before_model(self):
        for path in ["../x.json", r"..\x.json", "json/x.json", "C:/x.json", "CON.json", "x.csv"]:
            with self.subTest(path=path):
                self.spec["export_check"]["path"] = path
                self.assertTrue(self.cli(1)["error"])
                self.assertFalse(self.sent)

    def test_model_cannot_extend_interactive_draft(self):
        self.prepare()
        self.replies = [json.dumps({k: v for k, v in self.spec.items() if k != "plan_path"})]
        with self.assertRaisesRegex(ValueError, "验收草案字段不符"):
            propose(self.agent, f"{self.plan_path} | {browser.TASK}")


class ExportEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.page = dict(complete=True, rows=[dict(id="A", amount="42")], total_text="total=42")
        self.data = dict(rows=[dict(id="A", amount=42)], row_sum=42, total_text="total=42")

    def test_complete_discrepancies(self):
        for change in [dict(rows=[]), dict(rows=self.data["rows"] * 2),
                       dict(rows=[*self.data["rows"], dict(id="B", amount=0)]),
                       dict(row_sum=41), dict(total_text="total=042")]:
            with self.subTest(change=change):
                self.assertTrue(compare_export(self.page, self.data | change, "total="))
        self.page["total_text"] = self.data["total_text"] = "total=43"
        self.assertTrue(compare_export(self.page, self.data, "total="))

    def test_invalid_evidence_takes_priority_over_mismatch(self):
        self.page["total_text"] = "total=43"
        for change in [dict(row_sum=True), dict(row_sum=-1), dict(rows=[dict(id="A", amount=42.0)]),
                       dict(rows=[dict(id=" ", amount=42)]), dict(total_text="total=４２"),
                       dict(total_text="42"), dict(total_text="total=42\n"), dict(extra=1)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare_export(self.page, self.data | change, "total=")

    def test_other_run_and_changed_file(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        evidence = ExportEvidence(root / "plan.json", {"path": "a.json"})
        evidence.path.parent.mkdir(parents=True)
        evidence.path.write_text(json.dumps(self.data, indent=2), encoding="utf8")
        evidence.written(root / "current", evidence.path, self.data, 2)
        with self.assertRaises(ValueError):
            evidence.verify(root / "other")
        self.assertTrue(evidence.verify(root / "current"))
        evidence.path.write_text("{}", encoding="utf8")
        with self.assertRaises(ValueError):
            evidence.verify(root / "current")


if __name__ == "__main__":
    unittest.main()
