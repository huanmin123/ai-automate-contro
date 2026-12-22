"""Work-plan display overlay and deferred context-state checkpoint writes."""
import json
import threading
import unittest
from unittest.mock import patch

import httpx

import test_work_plan_auto as auto
import test_work_plan_progress as progress
import test_terminal_requests as support
import test_verify_terminal as verify
import test_acceptance_guard as guard
from ai_automate_contro.ai import langgraph_tools
from ai_automate_contro.ai.plan_quality import compute_plan_signature
from ai_automate_contro.ai.session_store import session_index_path
from ai_automate_contro.support.paths import path_from_text


def review(plan_path):
    return ("review_plan_quality", {"plan_path": str(plan_path), "user_request": "检查模型连通性"})


class WorkPlanFixture(unittest.TestCase):
    fixture = progress.WorkPlanProgress
    terminal = fixture.terminal
    send = fixture.send
    turn = fixture.turn
    system_text = fixture.system_text
    tool_messages = fixture.tool_messages
    assert_plan = fixture.assert_plan

    def setUp(self):
        self.fixture.setUp(self)


class DisconnectFixture(WorkPlanFixture):
    def send(self, request, **kwargs):
        if self.replies and self.replies[0] == "disconnect":
            def interrupted():
                yield b": connected\n\n"
                raise httpx.ReadError("offline stream interrupted", request=request)

            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  content=interrupted())
        return progress.WorkPlanProgress.send(self, request, **kwargs)


class AutoFixture(WorkPlanFixture):
    def setUp(self):
        auto.AutoProgress.setUp(self)


class WorkPlanDisplay(WorkPlanFixture):
    def snapshots_at_command(self, *calls):
        shots = []
        original = self.agent._work_plan_command

        def wrapped(message, update):
            result = original(message, update)
            with patch.object(self.agent, "_emit_system_output") as plan_output:
                self.agent.do_plan("")
            with patch.object(self.agent, "_emit_system_output") as status_output:
                self.agent.do_status("")
            shots.append({
                "state": self.agent._work_plan_state(),
                "plan": plan_output.call_args.args[0] if plan_output.call_args else "",
                "context": self.agent.client_status_snapshot()["context_state"],
                "status": json.loads(status_output.call_args.args[0])["context_state"],
            })
            return result

        with patch.object(self.agent, "_work_plan_command", side_effect=wrapped):
            self.turn(*calls)
        return shots

    def test_plan_and_status_show_committed_plan_immediately(self):
        shots = self.snapshots_at_command((progress.UPDATE, progress.PLAN))
        self.assertEqual(len(shots), 1)
        shot = shots[0]
        self.assertEqual(shot["state"], progress.PLAN)
        for field in ("context", "status"):
            self.assertEqual(shot[field].get("work_plan_items"), progress.PLAN["items"])
            self.assertEqual(shot[field].get("work_plan_summary"), progress.PLAN["summary"])
        self.assertIn("独立步骤甲", shot["plan"])
        self.assertIn("目标甲", shot["plan"])
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assert_plan(progress.PLAN)

    def test_goal_is_visible_in_overlay(self):
        goal = {"objective": "目标甲", "acceptance": ["完成"]}
        shots = self.snapshots_at_command((progress.UPDATE, dict(progress.PLAN, goal=goal)))
        state_goal = shots[0]["state"].get("goal")
        self.assertIsNotNone(state_goal)
        self.assertEqual(state_goal.get("objective"), "目标甲")
        self.assertEqual(state_goal.get("status"), "active")
        self.assertEqual(shots[0]["context"].get("work_plan_goal"), state_goal)
        self.assertEqual(shots[0]["status"].get("work_plan_goal"), state_goal)

    def test_rejected_update_keeps_display(self):
        self.turn((progress.UPDATE, progress.PLAN))
        calls = []
        original = self.agent._work_plan_command

        def wrapped(message, update):
            calls.append(update)
            return original(message, update)

        with patch.object(self.agent, "_work_plan_command", side_effect=wrapped):
            self.turn((progress.UPDATE, {"items": progress.PLAN["items"] * 2}))
        self.assertEqual(calls, [])
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assert_plan(progress.PLAN, updated=False)

    def test_new_and_resume_clear_overlay(self):
        self.turn((progress.UPDATE, progress.PLAN))
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        stale = {"items": [{"title": "残留", "status": "in_progress"}], "summary": "残留", "goal": None}
        self.agent._work_plan_overlay = dict(stale)
        self.agent.do_new("fresh")
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assertEqual(self.agent._work_plan_state(), {"items": [], "summary": ""})
        self.assertNotIn("work_plan_items", self.agent.client_status_snapshot()["context_state"])
        self.agent._work_plan_overlay = dict(stale)
        self.agent.do_resume("offline")
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assertEqual(self.agent._work_plan_state(), progress.PLAN)


class AutoDisplay(AutoFixture):
    def test_auto_advance_overlay(self):
        shots = []
        original = self.agent._work_plan_command

        def wrapped(message, update):
            result = original(message, update)
            shots.append(self.agent._work_plan_state())
            return result

        with patch.object(self.agent, "_work_plan_command", side_effect=wrapped):
            self.turn(self.update, self.validate)
        expected = auto.advanced(self.bound)
        self.assertEqual(len(shots), 2)
        self.assertEqual(shots[1], expected)
        self.assertEqual(shots[1]["goal"]["status"], "active")


class CheckpointTruth(unittest.TestCase):
    terminal = support.TerminalRequests.terminal
    send = support.TerminalRequests.send

    def setUp(self):
        support.TerminalRequests.setUp(self)
        self.agent = self.terminal()

    def test_round_trip_gate_and_index_loss_recovery(self):
        expected = compute_plan_signature(str(self.plan_path))
        seen = []
        original = langgraph_tools._enforce_run_plan_quality_gate

        def wrap(project_root, kwargs, provider):
            data = dict(provider()) if provider is not None else None
            seen.append(data)
            return original(project_root, kwargs, provider)

        self.replies = [
            support.REVIEW_AND_RUN, review(self.plan_path),
            ("run_plan", {"plan_path": str(self.plan_path)}),
            '{"ok":true,"message":"pong"}', "ok",
        ]
        with patch.object(langgraph_tools, "_enforce_run_plan_quality_gate", side_effect=wrap):
            result = self.agent.ask_once("probe")
        self.assertEqual(result["assistant_message"], "ok")
        self.assertEqual(seen[0]["latest_plan_quality_review_ok"], "true")
        self.assertEqual(seen[0]["latest_plan_quality_review_signature"], expected)
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertEqual(values.get("latest_plan_quality_review_ok"), "true")
        self.assertEqual(values.get("latest_plan_quality_review_signature"), expected)

        session_index_path(self.root).unlink()
        second = self.terminal()
        context = second._context_state()
        self.assertEqual(context.get("latest_plan_quality_review_ok"), "true")
        self.assertEqual(context.get("latest_plan_quality_review_signature"), expected)
        langgraph_tools._enforce_run_plan_quality_gate(
            self.root, {"plan_path": str(self.plan_path)}, second._quality_context,
        )


class ErrorPaths(DisconnectFixture):
    def test_invoke_text_error_discards_and_next_turn_does_not_write(self):
        self.replies = [(progress.UPDATE, progress.PLAN), review(self.plan_path), "disconnect"]
        with self.assertRaises(Exception):
            self.agent.ask_once("probe")
        self.assertIn("latest_plan_quality_review_ok", self.agent._runtime_context_state)
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assertFalse(getattr(self.agent, "_pending_context_state", {}).get("offline"))
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))
        self.replies = ["after"]
        self.agent.ask_once("probe")
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))

    def test_stream_exception_discards_pending(self):
        self.replies = [(progress.UPDATE, progress.PLAN), review(self.plan_path), "disconnect"]
        events = []
        self.agent.run_event_turn("probe", events.append)
        self.assertTrue(any(event.kind == "error" for event in events))
        self.assertIn("latest_plan_quality_review_ok", self.agent._runtime_context_state)
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assertFalse(getattr(self.agent, "_pending_context_state", {}).get("offline"))
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))


class StreamingCancel(WorkPlanFixture):
    def test_cancel_break_discards_pending(self):
        events = []

        def sink(event):
            events.append(event)
            if event.kind == "tool_finished" and event.data.get("tool_name") == "review_plan_quality":
                self.agent._cancel_agent_turn()

        self.replies = [(progress.UPDATE, progress.PLAN), review(self.plan_path), "done"]
        self.agent.run_event_turn("probe", sink)
        self.assertIn("latest_plan_quality_review_ok", self.agent._runtime_context_state)
        self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
        self.assertFalse(getattr(self.agent, "_pending_context_state", {}).get("offline"))
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))


class ResumeFlush(WorkPlanFixture):
    def interrupt_turn(self):
        self.replies = [support.REVIEW_AND_RUN, guard.APPROVE, review(self.plan_path), "done"]
        self.assertTrue(self.agent.ask_once("probe")["pending_approval"])
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))

    def assert_flushed_review(self):
        self.assertFalse(self.agent._current_interrupts())
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertEqual(values.get("latest_plan_quality_review_ok"), "true")
        self.assertEqual(values.get("latest_plan_quality_review_signature"),
                         compute_plan_signature(str(self.plan_path)))

    def test_reject_resume_flushes_context(self):
        self.interrupt_turn()
        self.agent.do_reject("skip-patch")
        self.assert_flushed_review()

    def test_approve_resume_flushes_context(self):
        self.interrupt_turn()
        self.agent.do_approve("")
        self.assert_flushed_review()

    def test_cancelled_resume_normal_return_discards_context(self):
        self.interrupt_turn()
        cancelled = []

        def sink(event):
            if event.kind == "assistant_delta" and event.text == "done":
                cancelled.append(self.agent._cancel_agent_turn())

        with self.agent.client_event_sink(sink):
            self.agent.do_reject("skip-patch")
        self.assertEqual(cancelled, [True])
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))
        self.assertFalse(getattr(self.agent, "_pending_context_state", {}).get("offline"))

    def test_flush_failure_retains_pending_and_next_turn_flushes(self):
        original_update = self.agent.graph.update_state
        fail = [True]

        def maybe_fail(config, update, **kwargs):
            if fail[0]:
                raise RuntimeError("flush failed offline")
            return original_update(config, update, **kwargs)

        with patch.object(self.agent.graph, "update_state", side_effect=maybe_fail):
            self.replies = [support.REVIEW_AND_RUN, review(self.plan_path), "done"]
            with self.assertRaisesRegex(RuntimeError, "flush failed offline"):
                self.agent.ask_once("probe")
            pending = getattr(self.agent, "_pending_context_state", {})
            self.assertTrue(pending.get("offline"))
            values = self.agent.graph.get_state(self.agent._graph_config()).values
            self.assertIsNone(values.get("latest_plan_quality_review_ok"))
            fail[0] = False
            self.replies = [support.REVIEW_AND_RUN, review(self.plan_path), "done"]
            self.agent.ask_once("probe")
            values = self.agent.graph.get_state(self.agent._graph_config()).values
            self.assertEqual(values.get("latest_plan_quality_review_ok"), "true")
            self.assertFalse(pending.get("offline"))

    def test_interrupt_thread_switch_and_resume(self):
        calls = []
        stage = ["initial"]
        original_update = self.agent.graph.update_state

        def wrapped_update(config, update, **kwargs):
            calls.append((stage[0], (config or {}).get("configurable", {}).get("thread_id"), sorted(update)))
            return original_update(config, update, **kwargs)

        with patch.object(self.agent.graph, "update_state", side_effect=wrapped_update):
            self.replies = [support.REVIEW_AND_RUN, review(self.plan_path), guard.APPROVE]
            self.assertTrue(self.agent.ask_once("probe")["pending_approval"])
            self.assertEqual(calls, [])
            self.assertTrue(getattr(self.agent, "_pending_context_state", {}).get("offline"))
            offline_config = {"recursion_limit": self.agent.graph_recursion_limit,
                              "configurable": {"thread_id": "offline"}}
            self.assertIsNone(self.agent.graph.get_state(offline_config).values.get(
                "latest_plan_quality_review_ok"))

            self.agent.do_new("other")
            self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
            self.assertNotIn("work_plan_items", self.agent.client_status_snapshot()["context_state"])
            stage[0] = "other"
            self.replies = [support.REVIEW_AND_RUN, review(self.plan_path), "done"]
            self.agent.ask_once("probe")
            self.assertTrue(calls)
            self.assertTrue(all(thread == "other" for _, thread, _ in calls))
            other_values = self.agent.graph.get_state(self.agent._graph_config()).values
            self.assertEqual(other_values.get("latest_plan_quality_review_ok"), "true")
            self.assertTrue(self.agent.graph.get_state(offline_config).interrupts)
            self.assertIsNone(self.agent.graph.get_state(offline_config).values.get(
                "latest_plan_quality_review_ok"))

            stage[0] = "resume"
            self.agent.do_resume("offline")
            self.assertIsNone(getattr(self.agent, "_work_plan_overlay", None))
            self.assertTrue(self.agent.graph.get_state(offline_config).interrupts)
            self.replies = ["done"]
            self.agent.do_reject("skip-patch")
            self.assertEqual([thread for name, thread, _ in calls if name == "resume"], ["offline"])
            self.assertFalse(self.agent.graph.get_state(offline_config).interrupts)
            offline_values = self.agent.graph.get_state(offline_config).values
            self.assertEqual(offline_values.get("latest_plan_quality_review_ok"), "true")
            self.assertEqual(offline_values.get("latest_plan_quality_review_signature"),
                             compute_plan_signature(str(self.plan_path)))
            self.assertFalse(getattr(self.agent, "_pending_context_state", {}).get("offline"))


class VerifyFlush(unittest.TestCase):
    prepare = verify.VerifyTerminal.prepare
    send = verify.VerifyTerminal.send
    turn = verify.VerifyTerminal.turn
    proposal = verify.VerifyTerminal.proposal
    confirm = verify.VerifyTerminal.confirm

    def setUp(self):
        verify.VerifyTerminal.setUp(self)

    def test_verify_success_flushes_review(self):
        self.html = '<div id="total">99</div>'
        command = self.proposal()
        self.confirm(command, "product_defect")
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertEqual(values.get("latest_plan_quality_review_ok"), "true")
        self.assertEqual(values.get("latest_plan_quality_review_signature"),
                         compute_plan_signature(str(self.plan_path)))

    def test_verify_cancel_after_review_discards(self):
        self.html = '<div id="total">99</div>'
        command = self.proposal()
        self.cancel_on_run = True
        self.confirm(command, "blocked")
        self.assertIn("latest_plan_quality_review_ok", self.agent._runtime_context_state)
        values = self.agent.graph.get_state(self.agent._graph_config()).values
        self.assertIsNone(values.get("latest_plan_quality_review_ok"))
        self.assertFalse(getattr(self.agent, "_pending_context_state", {}).get("offline"))


class InterleavingMissDict(dict):
    """Force two concurrent lookups to both miss when the dict is not locked."""

    def __init__(self):
        super().__init__()
        self.calls = 0
        self.guard = threading.Lock()
        self.second_entered = threading.Event()

    def get(self, key, default=None):
        with self.guard:
            self.calls += 1
            call = self.calls
        if call == 1:
            self.second_entered.wait(0.5)
            return default
        if call == 2:
            self.second_entered.set()
            return default if key not in self else super().get(key, default)
        return super().get(key, default)


class ContextWrites(unittest.TestCase):
    def test_concurrent_tool_updates_both_retained(self):
        from ai_automate_contro.ai.terminal import AITerminal

        agent = object.__new__(AITerminal)
        agent.thread_id = "t"
        agent._graph_running = True
        agent._pending_context_state = InterleavingMissDict()
        agent._ensure_turn_lock()
        errors = []
        barrier = threading.Barrier(2)

        def update(key):
            barrier.wait()
            try:
                agent._update_context_state({key: "v"})
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=update, args=(key,)) for key in ("latest_plan_quality_review_ok", "latest_plan_quality_review_signature")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(agent._pending_context_state["t"], {
            "latest_plan_quality_review_ok": "v",
            "latest_plan_quality_review_signature": "v",
        })
        self.assertEqual(agent._runtime_context_state, {
            "latest_plan_quality_review_ok": "v",
            "latest_plan_quality_review_signature": "v",
        })


if __name__ == "__main__":
    unittest.main()