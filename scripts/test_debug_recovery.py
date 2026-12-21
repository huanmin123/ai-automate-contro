"""Offline graph checks for debug lineage, approvals and interrupted waits."""
import asyncio
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

import test_acceptance_guard as guard
from test_terminal_requests import REVIEW_AND_RUN, work_plan
from ai_automate_contro.ai import debug_fix, plan_tools, terminal_tools
from ai_automate_contro.ai.run_recovery import RunBlocked, RunJournal
from ai_automate_contro.client.backend import AITerminalBackend
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace


class DebugRecovery(unittest.TestCase):
    send = guard.AcceptanceGuard.send

    def setUp(self):
        guard.AcceptanceGuard.setUp(self)
        self.agent = guard.AcceptanceGuard.terminal(self)
        self.journal = RunJournal(self.root)
        self.execute = self.enterContext(patch.object(plan_tools, "execute_plan", wraps=plan_tools.execute_plan))
        self.prompt = {"action": "manual_confirm", "prompt": "确认测试"}
        self.enterContext(patch("builtins.input", side_effect=AssertionError("unexpected console wait")))

    def workspace(self, wait=False):
        if wait:
            self.plan["steps"].insert(0, self.prompt)
            self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        workspace = create_debug_workspace(self.plan_path, self.root)
        args = dict(workspace=str(workspace.root))
        self.debug = ("run_debug_plan", args)
        self.fix = ("propose_debug_fix", dict(args, apply=True, run_after_apply=True))
        # Supply only the analysis and candidate. Patch, validation and nested run are real.
        analysis = dict(diagnosis={"kind": "locator"}, output_dir=str(self.root / "failed"),
                        failed_step={"step": 1, "action": "wait"})
        self.enterContext(patch.object(terminal_tools, "analyze_latest_run_failure_tool", return_value=analysis))
        proposal = dict(operation=dict(op="replace", path=["name"], value="repaired"))
        self.enterContext(patch.object(debug_fix, "build_debug_fix_proposals", return_value=[proposal]))
        self.enterContext(patch.object(debug_fix, "auto_apply_gate", return_value={"ok": True}))
        return workspace

    def test_nested_run_conflict(self):
        self.workspace()
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, self.fix, "end"]
        self.agent.ask_once(guard.TASK)
        result = json.loads(self.sent[-1]["messages"][-1]["content"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["debug_run"]["error_type"], "RunBlocked")
        self.assertEqual(self.execute.call_count, 1)

    def test_direct_copy_cannot_escape_pending_source(self):
        workspace = self.workspace()
        self.replies = [self.debug, "disconnect"]
        with self.assertRaisesRegex(Exception, "offline stream interrupted"):
            self.agent.ask_once("debug")
        record, = self.journal.pending()
        self.assertEqual(Path(record["source"]), self.plan_path.resolve())
        for folder in (workspace.source_copy_dir, workspace.injected_plan_dir):
            args = dict(plan_path=str(folder / "plan.json"))
            self.replies = [REVIEW_AND_RUN, ("review_plan_quality", dict(args, user_request=guard.TASK)),
                            ("run_plan", args), "end"]
            self.agent.ask_once(guard.TASK)
            result = json.loads(self.sent[-1]["messages"][-1]["content"])
            self.assertEqual(result.get("error_type"), "RunBlocked", result)
        self.assertEqual(self.execute.call_count, 1)

    def test_bad_manifest_before_reset(self):
        workspace = self.workspace()
        data = json.loads(workspace.manifest_path.read_text(encoding="utf8"))
        data["plan_path"] = str(workspace.injected_plan_dir / "plan.json")
        workspace.manifest_path.write_text(json.dumps(data), encoding="utf8")
        injected = workspace.injected_plan_dir / "plan.json"
        injected.write_text("sentinel", encoding="utf8")
        self.replies = [self.fix, "end"]
        with self.assertRaisesRegex(RunBlocked, "工作区"):
            self.agent.ask_once("debug")
        self.assertEqual(injected.read_text(encoding="utf8"), "sentinel")
        self.execute.assert_not_called()

    def test_cancel_nested_wait_and_approval_resume(self):
        self.workspace(wait=True)
        self.replies = [guard.APPROVE, self.fix, "unexpected"]
        self.assertTrue(self.agent.ask_once("prepare")["pending_approval"])
        events = []

        def sink(event):
            events.append(event)
            if event.kind == "approval_requested":
                self.agent._cancel_agent_turn()

        self.agent.run_event_turn("/reject no", sink)
        self.assertTrue(any(e.kind == "approval_requested" for e in events), [e.text for e in events])
        self.assertEqual(self.replies, ["unexpected"])
        record, = self.journal.pending()
        self.assertEqual(record["status"], "unknown")
        self.assertEqual(record["source"], str(self.plan_path.resolve()))
        self.assertFalse(self.agent._current_ai_confirmation())
        self.execute.assert_called_once()

    def test_pending_patch_keeps_completed_execution_unsettled(self):
        self.workspace()
        self.replies = [work_plan("提交调试补丁审批", "运行调试副本", "请求审批"), self.debug, guard.APPROVE]
        self.assertTrue(self.agent.ask_once("debug")["pending_approval"])
        record, = self.journal.pending()
        self.assertEqual(record["status"], "unknown")
        self.replies = ["end"]
        self.agent.do_reject("stop")
        self.assertEqual(self.journal.pending(), [record])

    def test_close_real_backend_while_waiting(self):
        self.workspace(wait=True)
        self.replies = [self.debug, "unexpected"]
        backend = AITerminalBackend(self.root)
        backend._terminal = self.agent

        async def exercise():
            stream = backend.stream("debug")
            try:
                async for event in stream:
                    if event.kind == "approval_requested":
                        record, = self.journal.pending()
                        with self.assertRaises(RunBlocked):
                            self.journal.reconcile(record["run_id"], "no_effect", "too early")
                        await backend.close()
                        return
                self.fail("manual wait not reached")
            finally:
                await stream.aclose()

        asyncio.run(asyncio.wait_for(exercise(), 15))
        self.assertEqual(self.replies, ["unexpected"])
        self.assertEqual(self.journal.pending()[0]["status"], "unknown")
        self.assertFalse(self.agent._current_ai_confirmation())

    def test_rejection_is_visible_before_waiter_resumes(self):
        self.workspace(wait=True)
        stop = Event()
        seen = []
        self.replies = [self.debug, "unexpected"]

        def sink(event):
            if event.kind == "approval_requested":
                with ThreadPoolExecutor(1) as pool:
                    handled = pool.submit(self.agent.submit_ai_confirmation_reply, "停止").result(timeout=5)
                    seen.append((handled, stop.is_set()))

        self.agent.run_event_turn("ordinary", sink, turn_stop=stop)
        self.assertEqual(seen, [(True, True)])
        self.assertEqual(self.replies, ["unexpected"])

    def test_pre_cancel_and_ordinary_stop(self):
        self.workspace(wait=True)
        stop = Event()
        stop.set()
        self.replies = [self.debug, "unexpected"]
        self.agent.run_event_turn("before", lambda event: None, turn_stop=stop)
        self.assertFalse(self.sent)
        self.execute.assert_not_called()
        events = []

        def sink(event):
            events.append(event)
            if event.kind == "approval_requested":
                self.agent.submit_ai_confirmation_reply("停止")

        self.agent.run_event_turn("ordinary", sink)
        self.assertTrue(any(e.kind == "approval_requested" for e in events), [e.text for e in events])
        self.assertEqual(self.replies, ["unexpected"])
        self.assertEqual(self.journal.pending()[0]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
