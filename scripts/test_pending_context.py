"""Inspect real offline terminal requests for source-scoped recovery notices."""
import json
import unittest
from unittest.mock import patch

import test_acceptance_guard as guard
from test_terminal_requests import REVIEW_AND_RUN
from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace


NOTICE = "当前计划未决运行"


class PendingContext(unittest.TestCase):
    setUp = guard.AcceptanceGuard.setUp
    send = guard.AcceptanceGuard.send
    terminal = guard.AcceptanceGuard.terminal

    def request(self, agent, path):
        self.replies = [("read_plan_package", dict(plan_path=str(path))), "done"]
        middleware = agent.summary_middleware
        original = middleware.request_inputs
        previews = []

        def capture(state):
            system, tools = original(state)
            previews.append(system.content)
            return system, tools

        with patch.object(middleware, "request_inputs", capture):
            agent.ask_once("读取当前计划")
        system = self.sent[-1]["messages"][0]["content"]
        self.assertEqual(system, previews[-1])
        after, _ = original(agent._context_state())
        self.assertNotIn("当前入口参数示例", after.content)
        self.assertNotIn(NOTICE, json.dumps(agent._context_state(), ensure_ascii=False))
        return system

    def reserve(self, journal, name, source):
        return journal.reserve(run_id=name, source=source, entry=source, output_dir=self.root / name,
                               signature="test", thread_id="offline", turn_id="earlier", call_id=name)

    def test_current_turn_and_completed_not_pending(self):
        agent = self.terminal()
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "done"]
        agent.ask_once(guard.TASK)
        self.assertTrue(json.loads(self.sent[-1]["messages"][-1]["content"])["ok"])
        self.assertNotIn(NOTICE, self.sent[-1]["messages"][0]["content"])
        self.assertNotIn(NOTICE, self.request(agent, self.plan_path))

    def test_source_only_after_reopen(self):
        journal = RunJournal(self.root)
        workspace = create_debug_workspace(self.plan_path, self.root)
        copy = workspace.injected_plan_dir / "plan.json"
        with self.reserve(journal, "unrelated", self.root / "other.json"):
            pass
        agent = self.terminal()
        self.assertNotIn(NOTICE, self.request(agent, self.plan_path))
        with self.reserve(journal, "prior", self.plan_path):
            self.assertIn("run_id=prior status=running", self.request(agent, copy))
        agent.close()
        agent = self.terminal()
        system = self.request(agent, copy)
        self.assertIn("run_id=prior status=unknown", system)
        self.assertIn("禁止自动重试", system)
        self.assertNotIn("unrelated", system)
        journal.reconcile("prior", "no_effect", "synthetic reservation only")
        self.assertNotIn(NOTICE, self.request(agent, copy))

    def test_missing_database_is_not_created(self):
        agent = self.terminal()
        path = self.root / ".keygen/ai-runs.sqlite"
        self.assertNotIn("无法确认当前计划", self.request(agent, self.plan_path))
        self.assertFalse(path.exists())
        (path.parent / "run-leases").mkdir()
        self.assertIn("无法确认当前计划", self.request(agent, self.plan_path))
        self.assertFalse(path.exists())

    def test_broken_database(self):
        agent = self.terminal()
        (self.root / ".keygen/ai-runs.sqlite").write_bytes(b"broken")
        self.assertIn("DatabaseError", self.request(agent, self.plan_path))


if __name__ == "__main__":
    unittest.main()
