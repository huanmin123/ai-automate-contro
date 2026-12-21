"""Exercise ordinary turn settlement through the real offline agent and executor."""
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
import sqlite3
from threading import Event
import unittest
from unittest.mock import patch

import httpx
import test_acceptance_guard as guard
from test_acceptance_stream import change
from test_terminal_requests import REVIEW_AND_RUN
from ai_automate_contro.ai import plan_tools, terminal
from ai_automate_contro.ai.context_budget import ContextBudget
from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.ai.terminal import AITerminal
from ai_automate_contro.ai.run_turn import RunTurn, current_turn, plan_call
from ai_automate_contro.ai.run_recovery import RunBlocked
from ai_automate_contro.app.cli import run_cli
from langgraph.errors import GraphRecursionError


class TurnRecovery(unittest.TestCase):
    def setUp(self):
        guard.AcceptanceGuard.setUp(self)
        self.agent = guard.AcceptanceGuard.terminal(self)
        self.execute = self.enterContext(patch.object(plan_tools, "execute_plan", wraps=plan_tools.execute_plan))
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call]
        self.truncate = False

    def send(self, request, **kwargs):
        response = guard.AcceptanceGuard.send(self, request, **kwargs)
        if callable(self.truncate) and self.execute.called:
            mutate, self.truncate = self.truncate, False
            return change(response, mutate)
        if self.truncate and self.execute.called:
            self.truncate = False
            return change(response, lambda frames: frames.pop(1))
        return response

    def unknown(self):
        self.assertEqual(self.execute.call_count, 1)
        pending, = RunJournal(self.root).pending()
        self.assertEqual(pending["status"], "unknown")
        return pending

    def blocked(self):
        self.assertEqual(self.execute.call_count, 1)
        tool = self.sent[-1]["messages"][-1]
        self.assertEqual(tool["role"], "tool")
        result = json.loads(tool["content"])
        self.assertFalse(result["ok"])
        self.assertIn("ai recovery", result["error"])

    def cancel_reserved(self, *, close=False, fail_update=False):
        journal = RunJournal(self.root)
        if fail_update:
            with closing(sqlite3.connect(journal.path)) as db, db:
                db.execute("""CREATE TRIGGER refuse_settlement BEFORE UPDATE ON runs
                              BEGIN SELECT RAISE(ABORT, 'settlement failed'); END""")
        turn = RunTurn(self.agent, Event())
        reserve = RunJournal.reserve
        registered = []

        @contextmanager
        def intercept(instance, **request):
            with reserve(instance, **request) as reservation:
                registered.append(journal.get(request["run_id"]))
                if close:
                    turn.close(False)
                else:
                    turn.stop.set()
                yield reservation

        token = current_turn.set(turn)
        try:
            with plan_call({"name": "run_plan", "id": "original"}, "thread", "turn"), \
                    patch.object(RunJournal, "reserve", intercept):
                result = plan_tools.run_plan_tool(self.root, self.plan_path)
        finally:
            current_turn.reset(token)
            turn.close(False)
        initial, = registered
        self.assertEqual(initial["status"], "running")
        self.execute.assert_not_called()
        self.assertFalse(turn.started)
        self.assertEqual(turn.recovery_hint(), "")
        self.assertFalse(result["ok"])
        self.assertFalse((self.plan_path.parent / "output").exists())
        return journal, journal.get(initial["run_id"]), result

    def reserve_again(self, journal, call_id):
        return journal.reserve(run_id="another", source=self.plan_path, entry=self.plan_path,
                               signature="test", output_dir=self.plan_path.parent / "output/new-another",
                               thread_id="thread", turn_id="new-turn", call_id=call_id)

    def check_not_started(self, close):
        journal, record, result = self.cancel_reserved(close=close)
        self.assertEqual(result["error_type"], "RunBlocked")
        self.assertIn("终端运行轮次已停止", result["error"])
        self.assertEqual(record["status"], "not_started")
        self.assertTrue(record["finished_at"])
        self.assertEqual(journal.pending(), [])
        with self.assertRaises(RunBlocked), self.reserve_again(journal, "original"):
            self.fail("replayed original call")
        with self.reserve_again(journal, "fresh") as reservation:
            reservation.not_started()

    def test_stop_before_handoff(self):
        self.check_not_started(False)

    def test_close_before_handoff(self):
        self.check_not_started(True)

    def test_settlement_failure_before_handoff(self):
        journal, record, result = self.cancel_reserved(fail_update=True)
        self.assertEqual(result["error"], "settlement failed")
        self.assertEqual(record["status"], "running")
        self.assertEqual(journal.pending(), [record])
        with self.assertRaises(RunBlocked), self.reserve_again(journal, "fresh"):
            self.fail("ignored pending run")

    def test_stop_after_handoff_without_output(self):
        turn = RunTurn(self.agent, Event())
        token = current_turn.set(turn)
        try:
            with plan_call({"name": "run_plan", "id": "entered"}, "thread", "turn"):
                with turn.execution(self.root, self.plan_path, self.plan_path.parent / "output/new-entered", "entered"):
                    turn.stop.set()
        finally:
            current_turn.reset(token)
            turn.close(False)
        self.assertIn("ai recovery show entered", turn.recovery_hint())
        journal = RunJournal(self.root)
        self.assertEqual(journal.get("entered")["status"], "unknown")
        with self.assertRaises(RunBlocked), self.reserve_again(journal, "fresh"):
            self.fail("ignored execution handoff")

    def test_success(self):
        self.replies.append("done")
        self.agent.ask_once(guard.TASK)
        self.execute.assert_called_once()
        directory = self.execute.call_args.kwargs["output_dir"]
        record = RunJournal(self.root).get(directory.name.split("-")[-1])
        self.assertEqual(record["status"], "completed")

    def test_recursion_after_execution_and_fresh_turn(self):
        self.agent.graph_recursion_limit = 20
        self.replies.extend([("select_tool_groups", {"groups": ["browser"]})] * 14)
        events = []
        with self.assertRaises(GraphRecursionError) as caught:
            self.agent.ask_once(guard.TASK, event_sink=events.append)
        pending = self.unknown()
        error, = [e for e in events if e.kind == "error"]
        command = "python main.py ai recovery show " + pending["run_id"]
        self.assertEqual(error.text.count(command), 1)
        self.assertIn(command, error.data["recovery_hint"])
        self.assertNotIn(command, str(caught.exception))
        self.assertIn(str(caught.exception), error.text)
        events.clear()
        self.replies = ["disconnect"]
        with self.assertRaises(httpx.ReadError):
            self.agent.ask_once(guard.TASK, event_sink=events.append)
        error, = [e for e in events if e.kind == "error"]
        self.assertNotIn("recovery_hint", error.data)
        self.assertNotIn(command, error.text)
        self.assertEqual(self.unknown(), pending)

    def test_interactive_disconnect(self):
        events = []
        self.replies.append("disconnect")
        self.agent.run_event_turn(guard.TASK, events.append)
        error, = [e for e in events if e.kind == "error"]
        self.assertIn("offline stream interrupted", error.text)
        self.assertEqual(error.text.count("ai recovery show " + self.unknown()["run_id"]), 1)

    def cli_disconnect(self, *options):
        self.replies.append("disconnect")
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(run_cli(self.root, ["ai", "ask", "--message", guard.TASK, *options]), 1)
        pending = self.unknown()
        command = "python main.py ai recovery show " + pending["run_id"]
        evidence = StringIO()
        with redirect_stdout(evidence):
            self.assertEqual(run_cli(self.root, command.split()[2:]), 0)
        self.assertEqual(json.loads(evidence.getvalue())["run"], pending)
        self.assertEqual(self.unknown(), pending)
        return out.getvalue(), err.getvalue(), command

    def test_cli_json(self):
        out, err, command = self.cli_disconnect("--json")
        self.assertEqual(err, "")
        result = json.loads(out)
        self.assertEqual(result["error_type"], "ReadError")
        self.assertEqual(result["error"], "offline stream interrupted")
        self.assertEqual(result["formatted_error"].count(command), 1)
        self.assertIn("禁止自动重试", result["formatted_error"])

    def test_permission_failure_after_execution(self):
        invoke = AITerminal._invoke_agent_text

        def fail_after_reply(agent, *args):
            invoke(agent, *args)
            raise PermissionError("checkpoint denied")

        self.assertIn("工作目录后重试", self.agent.format_error_message(PermissionError("checkpoint denied")))
        self.replies.append("done")
        out = StringIO()
        with patch.object(AITerminal, "_invoke_agent_text", fail_after_reply), redirect_stdout(out):
            self.assertEqual(run_cli(self.root, ["ai", "ask", "--message", guard.TASK,
                                                "--events", "--json", "--compact"]), 1)
        *events, result = map(json.loads, out.getvalue().splitlines())
        event, = [e for e in events if e["event"] == "error"]
        self.assertEqual(result["error_type"], "PermissionError")
        self.assertEqual(result["error"], "checkpoint denied")
        self.assertEqual(event["text"], result["formatted_error"])
        self.assertNotIn("工作目录后重试", event["text"])
        self.assertIn("ai recovery show " + self.unknown()["run_id"], event["text"])

    def test_cli_plain(self):
        out, err, command = self.cli_disconnect()
        self.assertEqual(out, "")
        self.assertIn("offline stream interrupted", err)
        self.assertEqual(err.count(command), 1)
        self.assertNotIn("设置环境变量后重试", err)

    def test_cli_events(self):
        out, err, command = self.cli_disconnect("--events")
        error, = [e for e in map(json.loads, out.splitlines()) if e["event"] == "error"]
        self.assertEqual(error["text"].count(command), 1)
        self.assertIn(command, error["data"]["recovery_hint"])
        self.assertEqual(err.count(command), 1)

    def test_multiple_sources_exclude_refused_reservation(self):
        turn = RunTurn(self.agent, Event())
        token = current_turn.set(turn)
        try:
            for name in ("first", "second", "refused"):
                entry = self.plan_path
                if name == "second":
                    entry = self.root / "plans/other/plan.json"
                    entry.parent.mkdir()
                    entry.write_bytes(self.plan_path.read_bytes())
                with plan_call({"name": "run_plan", "id": name}, "thread", "turn"):
                    execution = turn.execution(self.root, entry, entry.parent / "output" / name, name)
                    if name == "refused":
                        with self.assertRaises(RunBlocked), execution:
                            self.fail("reserved twice")
                    else:
                        with execution as outcome:
                            outcome["passed"] = name == "first"
            self.assertEqual(turn.recovery_hint().splitlines()[1:], [
                "python main.py ai recovery show first", "python main.py ai recovery show second",
            ])
        finally:
            current_turn.reset(token)
            turn.close(False)

    def test_same_source_different_call(self):
        self.replies.extend([self.run_call, "done"])
        self.agent.ask_once(guard.TASK)
        self.blocked()

    def test_disconnect_reopen_and_reconcile(self):
        self.replies.append("disconnect")
        with self.assertRaisesRegex(httpx.ReadError, "offline stream interrupted"):
            self.agent.ask_once(guard.TASK)
        pending = self.unknown()
        self.plan["steps"][0]["message"] = "changed"
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        other = AITerminal(self.root, thread_id="reopened")
        self.addCleanup(other.close)
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "blocked"]
        other.ask_once(guard.TASK)
        self.blocked()
        RunJournal(self.root).reconcile(pending["run_id"], "no_effect", "offline print only")
        self.assertEqual(self.execute.call_count, 1)
        self.replies = [REVIEW_AND_RUN, self.review, self.run_call, "done"]
        other.ask_once(guard.TASK)
        self.assertEqual(self.execute.call_count, 2)
        self.assertEqual(RunJournal(self.root).pending(), [])

    def test_budget_rejected_after_run(self):
        original = self.agent.context_budget

        def estimate(*args, **kwargs):
            budget = ContextBudget(5000) if self.execute.called else original
            return budget.estimate(*args, **kwargs)

        with patch.object(self.agent, "context_budget") as budget:
            budget.estimate.side_effect = estimate
            with self.assertRaisesRegex(ValueError, "上下文窗口不足"):
                self.agent.ask_once(guard.TASK)
        self.unknown()
        self.assertEqual(len(self.sent), 3)

    def test_truncated_arguments_with_finish_frame(self):
        def damage(frames):
            function = frames[0]["choices"][0]["delta"]["tool_calls"][0]["function"]
            function["arguments"] = function["arguments"][:-1] + ', "variable_overrides":'

        self.truncate = damage
        self.replies.extend([self.run_call, "unexpected"])
        with self.assertRaisesRegex(ValueError, "ai recovery"):
            self.agent.ask_once(guard.TASK)
        self.assertEqual(self.replies, ["unexpected"])
        self.unknown()

    def test_split_multiple_calls(self):
        def split(frames):
            batch = frames[0]["choices"][0]["delta"]["tool_calls"]
            rest = []
            for index, call in enumerate(batch):
                function = call["function"]
                rest.append(dict(index=index, function=dict(arguments=function["arguments"][2:])))
                function["arguments"] = function["arguments"][:2]
            frames.insert(1, dict(frames[0], choices=[dict(index=0, delta=dict(tool_calls=rest), finish_reason=None)]))

        self.truncate = split
        self.replies.extend([[("validate_plan", self.run_call[1]), ("read_plan_package", self.run_call[1])], "done"])
        self.assertEqual(self.agent.ask_once(guard.TASK)["assistant_message"], "done")
        self.assertEqual(len([m for m in self.sent[-1]["messages"][-2:] if m["role"] == "tool"]), 2)
        self.assertFalse(RunJournal(self.root).pending())

    def test_progress_length_after_execution_keeps_unknown(self):
        self.truncate = lambda frames: frames[1]["choices"][0].update(finish_reason="length")
        self.replies.extend([REVIEW_AND_RUN, "must not send"])
        with self.assertRaisesRegex(ValueError, "ai recovery"):
            self.agent.ask_once(guard.TASK)
        self.assertEqual(self.replies, ["must not send"])
        self.unknown()

    def test_truncated_answer(self):
        self.truncate = True
        self.replies.append("unfinished")
        with self.assertRaisesRegex(ValueError, "ai recovery"):
            self.agent.ask_once(guard.TASK)
        self.unknown()

    def test_truncated_tool_before_normal_answer(self):
        self.truncate = True
        self.replies.extend([self.run_call, "done"])
        with patch.object(terminal, "plan_call", wraps=terminal.plan_call) as dispatch:
            with self.assertRaisesRegex(ValueError, "ai recovery"):
                self.agent.ask_once(guard.TASK)
            dispatch.assert_called_once()
        self.assertEqual(self.replies, ["done"])
        self.unknown()


if __name__ == "__main__":
    unittest.main()
