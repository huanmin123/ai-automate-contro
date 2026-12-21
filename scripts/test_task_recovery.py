"""Exercise a new task thread with real checkpoints, tools and local run evidence."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_acceptance_guard as guard
from test_terminal_requests import REVIEW_AND_RUN
from ai_automate_contro.ai.image_attachments import ImageAttachment
from ai_automate_contro.ai.run_recovery import RunJournal, latest_for_source
from ai_automate_contro.app.cli import run_cli
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace


HINT = "历史执行线索"
BLOCKED = ("update_work_plan", {
    "goal": {"objective": "任务乙", "constraints": ["只读"], "acceptance": ["已检查", "已核实"]},
    "items": [{"title": "检查", "status": "completed"}, {"title": "核实", "status": "pending"}],
    "summary": "等待核实", "progress": {"status": "blocked", "blocker": "等待用户", "evidence": {"1": "自报"}},
})


class TaskRecovery(unittest.TestCase):
    setUp = guard.AcceptanceGuard.setUp
    send = guard.AcceptanceGuard.send
    terminal = guard.AcceptanceGuard.terminal

    def command(self, agent, text, *, error=False):
        events = []
        before = len(self.sent)
        agent.run_event_turn(text, events.append)
        self.assertEqual(before, len(self.sent))
        errors = [event.text for event in events if event.kind == "error"]
        self.assertEqual(bool(errors), error, errors)
        return "\n".join(event.text for event in events if event.kind in ("error", "system_output"))

    def successful_run(self, agent):
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "done"]
        agent.ask_once(guard.TASK)
        self.assertTrue(json.loads(self.sent[-1]["messages"][-1]["content"])["ok"])
        record = latest_for_source(self.root, self.plan_path)
        self.assertEqual(record["status"], "completed")
        return record

    def request(self, agent, *calls):
        self.replies = [*calls, "done"]
        middleware = agent.summary_middleware
        original = middleware.request_inputs
        previews = []

        def capture(state):
            system, tools = original(state)
            previews.append(system.content)
            return system, tools

        with patch.object(middleware, "request_inputs", capture):
            agent.ask_once("检查现场")
        system = self.sent[-1]["messages"][0]["content"]
        self.assertEqual(system, previews[-1])
        after, _ = original(agent._context_state())
        self.assertNotIn("当前入口参数示例", after.content)
        return system

    def reserve(self, source):
        journal = RunJournal(self.root)
        with journal.reserve(run_id="pending-b", source=source, entry=source, signature="test",
                             output_dir=self.root / "pending-b", thread_id="other", turn_id="t", call_id="c"):
            pass
        return journal

    def test_switch_plan_then_reopen_and_transfer_blocked_task(self):
        old = self.terminal()
        a = self.successful_run(old)
        original = self.plan_path.read_bytes()
        b = self.root.resolve() / "plans/second/plan.json"
        b.parent.mkdir()
        b.write_bytes(original)
        journal = self.reserve(b)
        pending = journal.get("pending-b")
        self.request(old, BLOCKED, ("read_plan_package", {"plan_path": str(b)}))
        plan = old._work_plan_state()
        self.assertEqual(plan["goal"]["status"], "blocked")
        prior = old.graph.get_state(old._graph_config()).config
        old.close()
        agent = self.terminal()
        self.assertEqual(agent._context_state()["current_plan_path"], str(b))
        text = self.command(agent, "/resume --task offline")
        self.assertIn("任务乙", text)
        self.assertIn("run_id=pending-b status=unknown", text)
        self.assertNotIn(a["run_id"], text)
        new_id = agent.thread_id
        self.assertNotEqual(new_id, "offline")
        self.assertEqual(agent._work_plan_state(), plan)
        self.assertFalse(agent._current_messages())
        self.assertFalse(agent._current_interrupts())
        self.assertEqual(set(agent._context_state()), {
            "current_plan_path", "work_plan_goal", "work_plan_items", "work_plan_summary",
        })
        self.assertNotIn("work_plan_turn_id", agent.graph.get_state(agent._graph_config()).values)
        agent.close()
        agent = self.terminal()
        self.assertEqual(agent.graph.get_state(agent._graph_config()).config, prior)
        self.command(agent, "/resume " + new_id)
        system = self.request(agent)
        for fragment in ("任务乙", "等待用户", "自报", "run_id=pending-b", "禁止自动重试"):
            self.assertIn(fragment, system)
        self.assertNotIn(a["run_id"], system)
        self.assertNotIn(HINT, system)
        self.assertEqual(journal.get("pending-b"), pending)
        journal.reconcile("pending-b", "no_effect", "synthetic reservation")
        self.assertNotIn("pending-b", self.request(agent))
        self.assertEqual(self.plan_path.read_bytes(), original)
        self.assertEqual(b.read_bytes(), original)

    def test_active_task_hint_and_gate_without_history(self):
        agent = self.terminal()
        record = self.successful_run(agent)
        old = agent._work_plan_state()
        self.command(agent, "/resume --task 1")
        self.assertEqual(agent._work_plan_state(), old)
        self.assertFalse(agent._current_messages())
        self.assertFalse(agent._quality_context().get("latest_plan_quality_review_ok"))
        system = self.request(agent)
        for fragment in (HINT, record["run_id"], record["output_dir"], "重新核对现场", "不能据此授权"):
            self.assertIn(fragment, system)
        self.assertNotIn("latest_plan_quality_review_ok", system)
        self.assertNotIn(HINT, str(agent._context_state()))
        self.request(agent, [self.review, self.run_call])
        for message in self.sent[-1]["messages"][-2:]:
            self.assertIn("update_work_plan", json.loads(message["content"])["error"])
        self.assertEqual(latest_for_source(self.root, self.plan_path)["run_id"], record["run_id"])
        self.replies = ["done"]
        agent.ask_once("验收", acceptance_file=self.path)
        self.assertNotIn(HINT, self.sent[-1]["messages"][0]["content"])

    def test_reject_approval_in_either_thread_and_attachments(self):
        agent = self.terminal()
        self.request(agent, REVIEW_AND_RUN)
        self.replies = [guard.APPROVE]
        self.assertTrue(agent.ask_once("申请补丁")["pending_approval"])
        interrupts = agent._current_interrupts()
        self.assertIn("待审批", self.command(agent, "/resume --task offline", error=True))
        self.command(agent, "/new another")
        self.assertIn("待审批", self.command(agent, "/resume --task offline", error=True))
        self.assertEqual(agent.thread_id, "another")
        self.request(agent, REVIEW_AND_RUN)
        self.command(agent, "/resume offline")
        self.assertIn("待审批", self.command(agent, "/resume --task another", error=True))
        self.assertEqual(agent._current_interrupts(), interrupts)
        self.command(agent, "/resume another")
        image = self.root / "pending.png"
        attachment = ImageAttachment(str(image), image, image.name, "image/png", 128)
        agent._pending_attachments.append(attachment)
        self.assertIn("待发附件", self.command(agent, "/resume --task another", error=True))
        self.assertTrue(agent._pending_attachments)
        self.assertIs(agent._pending_attachments[0], attachment)
        self.assertEqual(agent.thread_id, "another")

    def test_no_active_goal(self):
        agent = self.terminal()
        self.request(agent)
        self.assertIn("工作目标", self.command(agent, "/resume --task offline", error=True))
        self.request(agent, REVIEW_AND_RUN, ("update_work_plan", {
            "items": [{"title": "完成", "status": "completed"}],
            "progress": {"status": "completed", "evidence": {"1": "自报"}},
        }))
        self.assertEqual(agent._work_plan_state()["goal"]["status"], "completed")
        self.assertIn("工作目标", self.command(agent, "/resume --task offline", error=True))
        self.assertEqual(agent.thread_id, "offline")

    def test_invalid_history_matches_recovery_show(self):
        agent = self.terminal()
        self.successful_run(agent)
        record = self.successful_run(agent)
        for key, other in (("state", "result"), ("result", "state")):
            path = Path(record["output_dir"]) / (key + ".json")
            original = path.read_bytes()
            prefix = json.dumps(json.loads(original))[:-1]
            for tail in ('"extra":NaN', '"extra":1e999', '"extra":"\\ud800"', '"status":"passed"'):
                with self.subTest(key=key, tail=tail):
                    path.write_bytes((prefix + "," + tail + "}").encode())
                    output = StringIO()
                    with redirect_stdout(output):
                        code = run_cli(self.root, ["ai", "recovery", "show", record["run_id"]])
                    self.assertEqual(code, 0)
                    evidence = json.loads(output.getvalue())["local_evidence"]
                    self.assertEqual(evidence[other]["data"]["status"], "passed")
                    self.assertIn("error", evidence[key])
                    system = self.request(agent)
                    self.assertNotIn(HINT, system)
                    self.assertIn("无法复核历史执行证据", system)
                    self.assertIn(evidence[key]["error"], system)
            path.write_bytes(original)
            self.assertIn(HINT + " run_id=" + record["run_id"], self.request(agent))

    def test_expiry_drift_and_evidence_identity(self):
        agent = self.terminal()
        self.successful_run(agent)
        record = self.successful_run(agent)
        journal = RunJournal(self.root)
        self.assertIn(record["run_id"], self.request(agent))
        for days in (-8, 1):
            with journal._transaction() as db:
                timestamp = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
                db.execute("UPDATE runs SET finished_at=? WHERE run_id=?", (timestamp, record["run_id"]))
            self.assertNotIn(HINT, self.request(agent))
        with journal._transaction() as db:
            db.execute("UPDATE runs SET finished_at=? WHERE run_id=?", (record["finished_at"], record["run_id"]))
        original = self.plan_path.read_bytes()
        self.plan_path.write_text(json.dumps(dict(self.plan, name="changed")), encoding="utf8")
        self.assertNotIn(HINT, self.request(agent))
        self.plan_path.write_bytes(original)
        directory = Path(record["output_dir"])
        for filename, field in (("state.json", "plan_path"), ("state.json", "status"),
                                ("result.json", "output_dir"), ("result.json", "run_name")):
            path = directory / filename
            data = path.read_bytes()
            path.write_text(json.dumps({**json.loads(data), field: "other"}), encoding="utf8")
            system = self.request(agent)
            self.assertNotIn(HINT, system)
            self.assertIn("无法复核历史执行证据", system)
            path.write_bytes(data)
        self.assertIn(record["run_id"], self.request(agent))
        (directory / "result.json").rename(directory / "missing.json")
        self.assertIn("FileNotFoundError", self.request(agent))

    def test_newer_unknown_reconciled_and_debug_never_reuse_success(self):
        agent = self.terminal()
        self.successful_run(agent)
        workspace = create_debug_workspace(self.plan_path, self.root)
        copy = workspace.injected_plan_dir / "plan.json"
        self.assertNotIn(HINT, self.request(agent, ("read_plan_package", {"plan_path": str(copy)})))
        self.assertIn(HINT, self.request(agent, ("read_plan_package", {"plan_path": str(self.plan_path)})))
        journal = self.reserve(self.plan_path)
        system = self.request(agent)
        self.assertIn("run_id=pending-b", system)
        self.assertNotIn(HINT, system)
        journal.reconcile("pending-b", "no_effect", "synthetic reservation")
        self.assertNotIn(HINT, self.request(agent))


if __name__ == "__main__":
    unittest.main()
