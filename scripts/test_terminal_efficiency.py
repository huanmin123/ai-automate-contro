"""Validate the prompt rules and independent receipts using scripted offline replies."""
import json
import unittest

import compare_terminal_efficiency as bench


class PlanningBatch(unittest.TestCase):
    def exercise(self, *initial, serial=False):
        case = bench.Comparison()
        self.addCleanup(case.doCleanups)
        case.prepare("evidence")
        case.sizes = []
        agent = case.terminal()
        request = bench.TASK + ("每次只调用一个工具。" if serial else "")
        reads = [(name, {"plan_path": str(case.plan_path)}) for name in bench.groups.CASES["evidence"][1]]
        case.replies = [*initial, *reads, bench.FINISH, bench.ANSWER]
        self.assertEqual(agent.ask_once(request)["assistant_message"], bench.ANSWER)
        self.assertFalse(case.replies)
        self.assertEqual(len(case.sent), len(initial) + 4)
        self.assertEqual(agent._work_plan_state()["goal"]["status"], "completed")
        prompt = case.sent[0]["messages"][0]["content"]
        for rule in ("工具够用不重复选组", "首批只合并一次 update_work_plan 和一次 select_tool_groups",
                     "每次只调用一个工具时先规划再选组，保持串行", "两项回执均成功后才执行业务",
                     "部分成功只修正失败项", "禁止重复已执行的操作"):
            self.assertIn(rule, prompt)
        self.assertNotIn("先单独调用 update_work_plan", prompt)
        for body in case.sent[:len(initial) + 1]:
            messages = body["messages"]
            self.assertFalse(any(call["function"]["name"].startswith("read_latest_run_")
                                 for m in messages for call in m.get("tool_calls", [])))
        receipts = [m for m in agent._current_messages() if m.type == "tool"]
        self.assertEqual([m.name for m in receipts[-3:]], [reads[0][0], reads[1][0], bench.FINISH[0]])
        self.assertEqual(json.loads(receipts[-3].content)["content"], bench.groups.REPORT)
        self.assertEqual(json.loads(receipts[-2].content)["state"], bench.groups.STATE)
        return [(m.name, json.loads(m.content)) for m in receipts[:-3]]

    def test_single_tool_constraint(self):
        receipts = self.exercise(bench.START, bench.CHOOSE, serial=True)
        self.assertEqual([name for name, _ in receipts], [bench.START[0], bench.CHOOSE[0]])
        self.assertTrue(all(item["ok"] for _, item in receipts))

    def test_failed_selection_keeps_plan(self):
        invalid = (bench.CHOOSE[0], {"groups": ["browser", "desktop"]})
        receipts = self.exercise([bench.START, invalid], bench.CHOOSE)
        self.assertEqual([name for name, _ in receipts], [bench.START[0], invalid[0], bench.CHOOSE[0]])
        self.assertEqual([item["ok"] for _, item in receipts], [True, False, True])
        self.assertIn("browser 和 desktop 不能同时选择", receipts[1][1]["error"])

    def test_failed_plan_keeps_selection(self):
        name, plan = bench.START
        invalid = (name, dict(plan, items=plan["items"] * 2))
        receipts = self.exercise([invalid, bench.CHOOSE], bench.START)
        self.assertEqual([key for key, _ in receipts], [name, bench.CHOOSE[0], name])
        self.assertEqual([item["ok"] for _, item in receipts], [False, True, True])
        self.assertIn("最多只能有一个 in_progress", receipts[0][1]["error"])
        self.assertEqual(receipts[1][1]["groups"], ["evidence"])


if __name__ == "__main__":
    unittest.main()
