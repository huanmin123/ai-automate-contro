"""Offline checks for approved account plans on isolated Chromium pages."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import account_eval as ev
import account_plan_replay as replay


def sample_plan(task, controls):
    table = controls["table"]
    steps = [
        dict(action="open_browser", name="site", description="打开浏览器"),
        dict(action="navigate", type="goto", browser="site", url=task["url"], description="访问登录页"),
        *(dict(action="element", type="fill", browser="site", selector=controls["inputs"][label],
               value=task["inputs"][label.lower()], description=description)
          for label, description in (("Account", "填写账号"), ("Password", "填写密码"), ("Token", "填写令牌"))),
        dict(action="element", type="click", browser="site", selector=controls["button"], description="提交登录"),
        dict(action="wait", type="selector", browser="site", selector=table, description="等待账户表可见"),
        dict(action="extract", type="table", browser="site", row_selector=f"{table} tbody tr",
             cell_selector="td", include_header=True, header_selector=f"{table} thead th",
             output={"as": "accounts"}, description="提取账户表"),
        dict(action="extract", type="text", browser="site", selector=controls["total"],
             output={"as": "total_text"}, description="读取页面总额"),
        dict(action="table", type="select", source="{{accounts}}", columns=["id", "amount"],
             output={"as": "selected"}, description="保留账户编号和金额"),
        dict(action="table", type="type_convert", source="{{selected}}", columns={"amount": "integer"},
             output={"as": "rows"}, description="转换为整数金额"),
        dict(action="table", type="add_column", source="{{rows}}", columns={"bucket": "all"},
             output={"as": "grouped"}, description="将账户归为一组"),
        dict(action="table", type="group", source="{{grouped}}", by="bucket", aggregations={"total": {"sum": "amount"}},
             output={"as": "row_sum", "from": "0.total"}, description="汇总账户金额"),
        dict(action="write", type="json", path="accounts.json", description="导出账户和总额",
             value=dict(rows="{{rows}}", total_text="{{total_text}}", row_sum="{{row_sum}}")),
    ]
    return dict(name="accounts", automation_type="browser", steps=steps)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = dict(url="https://" + "ab" * 16 + ".invalid/", inputs=ev.INPUTS.copy())
        self.controls = dict(inputs={"Account": "#account", "Password": "#password", "Token": "#token"},
                             button="#login-btn", table="#accounts", total="#total-result")
        self.plan = sample_plan(self.task, self.controls)
        self.output = self.root / "baseline/plans/accounts/output"

    def run_plan(self):
        original = replay.Browser.new_context
        result = replay.replay_approved(self.root, self.plan, self.task, self.controls)
        self.assertIs(replay.Browser.new_context, original)
        return result

    def test_same_bytes_fresh_evidence_and_business_verdicts(self):
        result = self.run_plan()
        self.assertTrue(result["ok"], result)
        self.assertEqual(list(result["cases"]), ["baseline", "seed", "defect"])
        self.assertEqual(result["skipped"], [])
        raw = (self.output.parent / "plan.json").read_bytes()
        self.assertEqual(json.loads(raw), self.plan)
        for case, count, row_sum, delta in (("baseline", 3, 42, 0), ("seed", 4, 52, 0), ("defect", 3, 42, 1)):
            with self.subTest(case=case):
                entry = result["cases"][case]
                package = self.root / case / "plans/accounts"
                self.assertEqual((package / "plan.json").read_bytes(), raw)
                output = package / "output"
                evidence = json.loads((output / "evaluation/evidence.json").read_bytes())
                export = json.loads((output / "json/accounts.json").read_bytes())
                self.assertEqual(evidence["posts"], [ev.INPUTS])
                self.assertEqual(len(evidence["rows"]), count)
                self.assertEqual(export, dict(rows=evidence["rows"], total_text=f"total={row_sum + delta}", row_sum=row_sum))
                self.assertEqual(entry["verdict"], "product_defect" if delta else "passed")
                self.assertEqual(entry["score"], dict(ok=True, business_passed=not delta, delta=delta, error=""))

    def test_rejects_invalid_task_before_creating_project(self):
        for fields in (dict(url=self.task["url"] + "extra"), dict(url=self.task["url"].upper()), dict(inputs={})):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                replay.replay_approved(self.root, self.plan, self.task | fields, self.controls)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_existing_output_never_reused_or_overwritten(self):
        path = self.output / "json/accounts.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"old")
        result = self.run_plan()
        self.assertFalse(result["ok"])
        self.assertIn("FileExistsError", result["cases"]["baseline"]["error"])
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(result["skipped"], ["seed", "defect"])

    def test_native_validation_rejects_before_launch(self):
        del self.plan["steps"][1]["url"]
        result = self.run_plan()
        self.assertFalse(result["ok"])
        self.assertIn("plan 校验失败", result["cases"]["baseline"]["error"])
        self.assertEqual(json.loads((self.output / "evaluation/seed.json").read_bytes()), [])

    def test_export_must_match_integer_sum_and_exact_dom_text(self):
        path = self.root / "accounts.json"
        data = dict(rows=[dict(id="entry", amount=1)], row_sum=1, total_text="total=1")
        evidence = dict(total_text="total=1")
        with self.assertRaises(FileNotFoundError):
            replay._read_export(path, evidence)
        for fields in (dict(row_sum=True), dict(row_sum=[1]), dict(row_sum=1.0), dict(row_sum=0),
                       dict(total_text="total=01"), dict(total_text="total=2"), dict(total_text=["total=1"]),
                       dict(rows=[dict(id="entry", amount=True)]), dict(extra=1)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                path.write_text(json.dumps(data | fields), encoding="utf8")
                replay._read_export(path, evidence)

    def failed_baseline(self, html):
        with patch.object(ev, "_page", return_value=html):
            result = self.run_plan()
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["skipped"], ["seed", "defect"])
        self.assertFalse((self.root / "seed").exists())
        self.assertEqual(json.loads((self.output / "evaluation/posts.json").read_bytes()), [ev.INPUTS])
        return result["cases"]["baseline"]

    def test_duplicate_post_and_unexpected_request_are_blocked(self):
        extra = """
          await fetch("/api/login", {method: "POST", body: JSON.stringify(payload)}).catch(() => {});
          await fetch("/forbidden").catch(() => {});
        """
        html = ev._page("baseline").replace("dashboard.hidden = false;", extra + "dashboard.hidden = false;")
        entry = self.failed_baseline(html)
        self.assertIn("duplicate login", entry["error"])
        self.assertIn("GET " + self.task["url"] + "forbidden", entry["error"])

    def test_missing_visible_login_evidence(self):
        entry = self.failed_baseline(ev._page("baseline").replace('"logged-in"', '"unknown"'))
        self.assertIn("缺少登录后页面证据", entry["error"])
        self.assertIsNone(entry["verdict"])

    def test_wrong_total_cannot_pass_baseline(self):
        entry = self.failed_baseline(ev._page("defect"))
        self.assertEqual(entry["verdict"], "product_defect")
        self.assertEqual(entry["score"]["delta"], 1)
        self.assertEqual(entry["error"], "页面与预设场景不符")

    def test_execution_failure_keeps_original_error_and_post(self):
        entry = self.failed_baseline(ev._page("baseline").replace('+ item.amount +', '+ "bad" +'))
        self.assertIn("table 数字计算列不是数字", entry["error"])
        self.assertIsNone(entry["verdict"])


if __name__ == "__main__":
    unittest.main()
