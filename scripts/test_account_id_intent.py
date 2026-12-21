"""Account ID columns must not imply login or erase real credentials."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.plan_quality import _profile_request, review_plan_quality_tool


class AccountIntent(unittest.TestCase):
    def test_column(self):
        for request in ("提取账户 id 和 amount", "读取账号ID列", "导出用户 Id 字段"):
            with self.subTest(request=request):
                self.assertEqual(_profile_request(request, "", "")["account_values"], [])

    def test_credentials(self):
        for request, value in [
            ("账号=id，提取账户 ID", "id"), ("提取账户：id", "id"),
            ("提取账户 ID，登录", "ID"), ("提取账户 ID，密码 secret", "ID"),
            ("账号 id", "id"), ("读取账号 id123", "id123"), ("提取用户 ID，账号 alice", "alice"),
            ("提取账户 id=alice", "id"),
        ]:
            with self.subTest(request=request):
                self.assertEqual(_profile_request(request, "", "")["account_values"], [value])

    def test_review(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "plans/query/plan.json"
            path.parent.mkdir(parents=True)
            for selector in ("#account", "#filter"):
                plan = dict(name="query", automation_type="browser", steps=[
                    dict(action="open_browser", name="web", description="打开浏览器"),
                    dict(action="navigate", type="goto", browser="web", url="http://127.0.0.1/", description="打开页面"),
                    dict(action="element", type="fill", browser="web", selector=selector, value="active", description="筛选"),
                    dict(action="extract", type="text", browser="web", selector="#items",
                         output={"as": "items"}, description="读取明细")])
                path.write_text(json.dumps(plan), encoding="utf8")
                for request, expected in [("提取账户 id 和 amount", None),
                                          ("账号=id，提取账户 ID", "missing_login_submit_or_handoff"
                                           if selector == "#account" else "missing_account_fill")]:
                    with self.subTest(selector=selector, request=request):
                        result = review_plan_quality_tool(root, plan_path=path, user_request=request)
                        if expected:
                            self.assertIn(expected, [issue["code"] for issue in result["issues"]])
                        else:
                            self.assertTrue(result["ok"], result["issues"])


if __name__ == "__main__":
    unittest.main()
