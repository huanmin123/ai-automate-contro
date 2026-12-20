"""Thread goal lifecycle through the terminal graph, using offline SSE."""
import json
import unittest

import test_work_plan_progress as progress
from test_work_plan_auto import bound_plan


GOAL = dict(objective="核对十二月订单", constraints=["只读源表"], acceptance=["总数一致", "日期无越界"])
ACTIVE = dict(GOAL, status="active", blocker="", evidence=[])
BLOCKED = dict(ACTIVE, status="blocked", blocker="等待提供报表编号")
DONE = dict(ACTIVE, status="completed", evidence=["两表均为 123 条", "最晚为十二月三十一日"])
START = dict(progress.PLAN, goal=GOAL)
BLOCK = dict(status="blocked", blocker=BLOCKED["blocker"])
COMPLETE = dict(status="completed", evidence={"2": DONE["evidence"][1], "1": DONE["evidence"][0]})
FINISH = dict(progress.NEXT, goal=DONE)


class WorkGoal(unittest.TestCase):
    fixture = progress.WorkPlanProgress
    terminal = fixture.terminal
    send = fixture.send
    turn = fixture.turn
    setUp = fixture.setUp
    system_text = fixture.system_text
    assert_plan = fixture.assert_plan

    def check_plan(self, plan, *, updated=True):
        self.assert_plan(plan, updated=updated)
        state = self.agent.client_status_snapshot()["context_state"]
        self.assertEqual(state.get("work_plan_goal"), plan.get("goal"))

    def test_restore_isolate_replace_and_clear(self):
        blocked = dict(START, goal=BLOCKED)
        self.turn((progress.UPDATE, dict(START, progress=BLOCK)))
        self.check_plan(blocked)
        self.assertEqual(json.loads(self.fixture.tool_messages(self, "call_1")["call_1"])["goal"], BLOCKED)
        other = progress.support.AITerminal(self.root, thread_id="unrelated")
        self.addCleanup(other.close)
        self.agent = other
        self.turn()
        self.assertNotIn(BLOCKED["objective"], self.system_text(-1))
        self.assertFalse(other._work_plan_state().get("goal"))
        self.agent = self.terminal()
        self.turn()
        self.check_plan(blocked, updated=False)
        for value in [BLOCKED["objective"], BLOCKED["blocker"], *BLOCKED["constraints"], *BLOCKED["acceptance"]]:
            self.assertIn(value, self.system_text(-1))
        replacement = dict(START, goal=dict(GOAL, objective="切换到一月订单"))
        self.turn((progress.UPDATE, replacement))
        self.check_plan(dict(START, goal=dict(ACTIVE, objective="切换到一月订单")))
        self.assertNotIn(BLOCKED["objective"], self.system_text(-1))
        self.assertNotIn(BLOCKED["blocker"], self.system_text(-1))
        self.turn((progress.UPDATE, dict(items=[], goal=None)))
        self.check_plan(dict(items=[], summary=""))
        self.agent = self.terminal()
        self.turn()
        self.assertNotIn(replacement["goal"]["objective"], self.system_text(-1))
        self.assertFalse(self.agent._work_plan_state().get("goal"))

    def test_keep_complete_and_reopen(self):
        self.turn((progress.UPDATE, START))
        for change in (progress.NEXT, dict(progress.NEXT, goal=None)):
            self.turn((progress.UPDATE, change))
            self.check_plan(dict(progress.NEXT, goal=ACTIVE))
        self.turn((progress.UPDATE, dict(progress.NEXT, progress=COMPLETE)))
        self.check_plan(FINISH)
        for proof in DONE["evidence"]:
            self.assertIn(proof, self.system_text(-1))
        for change in (progress.PLAN, dict(items=[dict(title="其他任务", status="completed")], goal=None)):
            self.turn((progress.UPDATE, change))
            self.check_plan(FINISH, updated=False)
        self.turn((progress.UPDATE, dict(progress.PLAN, progress={"status": "active"})))
        self.check_plan(dict(progress.PLAN, goal=dict(ACTIVE, evidence=DONE["evidence"])))
        self.turn((progress.UPDATE, dict(items=[])))
        self.check_plan(dict(items=[], summary=""))

    def test_sparse_evidence_survives_reopen_and_resets_on_replacement(self):
        self.turn((progress.UPDATE, START))
        second = {"2": DONE["evidence"][1]}
        self.turn((progress.UPDATE, dict(progress.PLAN, progress=dict(BLOCK, evidence=second))))
        blocked = dict(progress.PLAN, goal=dict(BLOCKED, evidence=["", second["2"]]))
        self.check_plan(blocked)
        self.agent = self.terminal()
        self.turn()
        self.check_plan(blocked, updated=False)
        self.assertIn(second["2"], self.system_text(-1))
        first = dict(status="completed", evidence={"1": DONE["evidence"][0]})
        self.turn((progress.UPDATE, dict(progress.NEXT, progress=first)))
        self.check_plan(FINISH)
        self.turn((progress.UPDATE, dict(START, goal=dict(GOAL, objective="新任务"))))
        self.check_plan(dict(progress.PLAN, goal=dict(ACTIVE, objective="新任务")))
        self.assertNotIn(second["2"], self.system_text(-1))

    def test_invalid_update_is_atomic(self):
        self.turn((progress.UPDATE, dict(progress.NEXT, progress=COMPLETE)))
        self.assertEqual(self.agent._work_plan_state(), dict(items=[], summary=""))
        self.assertFalse(any(e.kind == "work_plan_updated" for e in self.events))
        self.turn((progress.UPDATE, START))
        for change in [
            dict(START, items=[]),
            dict(START, goal=dict(GOAL, objective="  ")),
            dict(START, goal=dict(GOAL, acceptance=["  "])),
            dict(START, goal=dict(GOAL, acceptance=[])),
            dict(START, goal=ACTIVE),
            dict(progress.PLAN, progress=dict(BLOCK, blocker=" ")),
            dict(progress.PLAN, progress=dict(status="active", blocker="过时阻塞")),
            dict(progress.PLAN, progress=COMPLETE),
            dict(progress.NEXT, goal=GOAL, progress=COMPLETE),
            dict(progress.NEXT, progress={"evidence": {"1": "缺少状态"}}),
            dict(progress.NEXT, progress=dict(COMPLETE, evidence={"1": "仅一项"})),
            dict(progress.NEXT, progress=dict(COMPLETE, evidence={"1": "已核对", "2": " "})),
            *[dict(progress.NEXT, progress=dict(status="active", evidence={k: "非法编号"}))
              for k in ("0", "01", "-1", "3", "abc")],
        ]:
            with self.subTest(change=change):
                self.turn((progress.UPDATE, change))
                self.check_plan(dict(START, goal=ACTIVE), updated=False)

    def test_limit_before_truncation(self):
        twelve = dict(START, items=[dict(title=str(i), status="completed") for i in range(12)])
        thirteen = twelve["items"] + [dict(title="不能遗漏", status="pending")]
        self.turn((progress.UPDATE, progress.PLAN))
        self.turn((progress.UPDATE, dict(START, items=thirteen)))
        self.check_plan(progress.PLAN, updated=False)
        self.turn((progress.UPDATE, twelve))
        self.check_plan(dict(twelve, goal=ACTIVE))
        for change in (dict(START, items=thirteen), dict(items=thirteen)):
            self.turn((progress.UPDATE, change))
            self.check_plan(dict(twelve, goal=ACTIVE), updated=False)

    def test_block_and_resume_auto_progress(self):
        plan = bound_plan(self.plan_path.parent)
        plan["items"] = plan["items"][:1]
        blocked = dict(plan, goal=BLOCKED)
        self.turn((progress.UPDATE, dict(plan, goal=GOAL, progress=BLOCK)), self.validate)
        self.check_plan(blocked)
        active = dict(plan, goal=ACTIVE)
        self.turn((progress.UPDATE, dict(plan, progress={"status": "active"})), self.validate)
        expected = dict(active, items=[dict(active["items"][0], status="completed")])
        updates = [e.data for e in self.events if e.kind == "work_plan_updated"]
        self.assertEqual(updates, [active, expected])
        self.agent = self.terminal()
        self.turn()
        self.check_plan(expected, updated=False)


if __name__ == "__main__":
    unittest.main()
