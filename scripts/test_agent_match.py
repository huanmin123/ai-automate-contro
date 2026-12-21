"""Local plan matching, without a browser or model."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_automate_contro.app.agent_match import match_plans


class AgentMatch(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.plans = [
            dict(plan_id="p1", name="库存查询", tags=["stock lookup", "华北"]),
            dict(plan_id="p2", name="库存查询", tags=["华南"]),
            dict(plan_id="p3", name="客户导出", tags=["export"]),
        ]
        self.paths = {}
        for plan in self.plans:
            path = root / plan["plan_id"] / "plan.json"
            path.parent.mkdir()
            variables = dict(地区="private", 行为类型="", sku="", count=1, enabled=True, last="", config="", data=[])
            path.write_text(json.dumps(dict(variables=variables)), encoding="utf-8")
            self.paths[plan["plan_id"]] = path

    def match(self, query):
        result = match_plans(self.plans, self.paths, query)
        self.assertNotIn("private", str(result))
        return result

    def test_ambiguity_and_no_match(self):
        result = self.match("库存查询 sku=华北")
        self.assertIsNone(result["selected_id"])
        self.assertEqual(len(result["matches"]), 2)
        for query in ("", "未知", "sku=华北"):
            self.assertEqual(self.match(query), dict(matches=[], selected_id=None))

    def test_explicit_values(self):
        result = self.match('Stock Lookup 地区为“北 京”，sku = "A B" count: -3.5 enabled：false')
        self.assertEqual(result["selected_id"], "p1")
        top = result["matches"][0]
        self.assertTrue(top["reasons"])
        self.assertEqual(top["variables"], dict(地区="北 京", sku="A B", count=-3.5, enabled=False))
        self.assertIs(top["variables"]["enabled"], False)

    def test_terms_and_omitted_values(self):
        result = self.match("请导出所有客户")
        self.assertEqual(result["selected_id"], "p3")
        self.assertEqual(result["matches"][0]["variables"], {})
        self.assertEqual(self.match("库存查询 华南")["selected_id"], "p2")

    def test_task_and_explicit_keys_containing_wei(self):
        self.plans[0].update(name="用户行为分析", tags=["客户 行为统计"])
        for task in ("用户行为分析", "客户 行为统计"):
            self.assertEqual(self.match(task)["selected_id"], "p1")
            for op in ("=", "：", " : "):
                result = self.match(f"  {task} 行为类型{op}浏览")
                self.assertEqual(result["selected_id"], "p1")
                self.assertEqual(result["matches"][0]["variables"], {"行为类型": "浏览"})
        result = self.match("用户行为分析 未知行为=浏览")
        self.assertIsNone(result["selected_id"])
        self.assertIn("主计划未声明变量：未知行为", result["matches"][0]["issues"])
        self.assertFalse(self.match("用户行为分析=浏览")["matches"])

    def test_assignment_after_short_task(self):
        self.plans[0].update(name="库存", tags=["库存 地区为杭州"])
        self.plans[1].update(tags=["库存查询", "库存报表", "库存明细"])
        for task in ("库存 地区为杭州", "库存 地区=杭州"):
            self.plans[1]["name"] = task
            result = self.match(task)
            self.assertEqual(result["selected_id"], "p1")
            self.assertEqual(result["matches"][0]["variables"], {"地区": "杭州"})
        self.plans[0]["tags"] = []
        self.plans[1]["name"] = "库存 地区为杭州"
        self.plans[2]["name"] = "库存"
        self.assertIsNone(self.match("库存 地区为杭州")["selected_id"])

    def test_invalid_values(self):
        missing = self.match("华北 sku= count:2")
        self.assertIsNone(missing["selected_id"])
        self.assertEqual(missing["matches"][0]["variables"], {"count": 2})
        for invalid in ("sku=A sku=B", "sku=A sku=A", "count=1e999", "count=true",
                        'count="2"', "enabled=0", "sku={{last}}", "other=1", "last=x",
                        "config=x", "data=3", "data=1e999", "sku=", 'sku="open', 'sku="A"B', "sku=New York"):
            with self.subTest(invalid=invalid):
                result = self.match("华北 地区为杭州 " + invalid)
                self.assertIsNone(result["selected_id"])
                top = result["matches"][0]
                self.assertTrue(top["issues"])
                self.assertEqual(top["variables"], dict(地区="杭州"))


if __name__ == "__main__":
    unittest.main()
