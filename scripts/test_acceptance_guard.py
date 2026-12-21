"""Offline acceptance checks through the real CLI, agent and checkpoint store."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest

import httpx

import test_terminal_requests as support
import test_work_plan_progress as batches
from ai_automate_contro.app.cli import run_cli
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace


CLAIM = "MODEL_CLAIMS_SUCCESS"
TASK = "打印 offline"
APPROVE = ("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True})


class AcceptanceGuard(unittest.TestCase):
    terminal = support.TerminalRequests.terminal

    def setUp(self):
        support.TerminalRequests.setUp(self)
        self.plan["steps"] = [{"action": "print", "message": "offline"}]
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        self.path = self.root / "acceptance.json"
        args = dict(plan_path=str(self.plan_path))
        self.spec = dict(args, session="test", page="main", url="https://offline.invalid/",
                         checks=[dict(selector="#total", text="100")])
        self.path.write_text(json.dumps(self.spec), encoding="utf8")
        self.review = ("review_plan_quality", dict(args, user_request=TASK))
        self.run_call = ("run_plan", args)
        self.change_plan = False

    def send(self, request, **kwargs):
        if self.replies[0] == "disconnect":
            def interrupted():
                yield b': connected\n\n'
                raise httpx.ReadError("offline stream interrupted", request=request)

            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  content=interrupted())
        if self.change_plan and self.replies[0] == self.run_call:
            self.plan["steps"][0]["message"] = "changed"
            self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        return batches.WorkPlanProgress.send(self, request, **kwargs)

    def cli(self, *options):
        output = StringIO()
        with redirect_stdout(output):
            code = run_cli(self.root, ["ai", "ask", "--message", TASK, *options])
        return code, output.getvalue()

    def test_effective_graph_limit(self):
        from unittest.mock import patch
        from langgraph.errors import GraphRecursionError

        for configured in (None, 12):
            with self.subTest(configured=configured):
                if configured:
                    path = self.root / "plans/config.json"
                    config = json.loads(path.read_text(encoding="utf8"))
                    config["ai_services"]["default"]["graph_recursion_limit"] = configured
                    path.write_text(json.dumps(config), encoding="utf8")
                agent = self.terminal()
                observed = []
                invoke = agent._invoke_agent_text

                def capture(*args):
                    observed.append((agent._graph_config()["recursion_limit"],
                                     agent.client_status_snapshot()["context_window"]["graph_recursion_limit"]))
                    return invoke(*args)

                self.replies = [CLAIM]
                with patch.object(agent, "_invoke_agent_text", capture):
                    agent.ask_once(TASK, acceptance_file=self.path)
                self.assertEqual(observed, [(configured or 128, configured or 128)])
                self.assertEqual(agent._graph_config()["recursion_limit"], configured or 160)
                self.assertEqual(agent.client_status_snapshot()["context_window"]["graph_recursion_limit"],
                                 configured or 160)
                if configured:
                    self.replies = [("select_tool_groups", {"groups": ["browser"]})] * 8
                    with self.assertRaises(GraphRecursionError):
                        agent.ask_once("probe")

    def test_cli_claim_without_execution(self):
        self.replies = [CLAIM] * 3
        options = ("--acceptance-file", str(self.path))
        code, text = self.cli(*options, "--json")
        self.assertEqual(code, 1, text)
        result = json.loads(text)
        self.assertEqual(result["assistant_message"], CLAIM)
        summary = result["acceptance"]
        self.assertEqual(summary["scope"], "turn")
        self.assertEqual(summary["verdict"], "insufficient_evidence")
        self.assertIsNone(summary["run_id"])
        self.assertIsNone(summary["report_path"])
        self.assertEqual({t["function"]["name"] for t in self.sent[0]["tools"]},
                         {"read_plan_package", "validate_plan", "review_plan_quality",
                          "inspect_web_page", "run_plan"})
        code, text = self.cli(*options)
        self.assertEqual(code, 1, text)
        self.assertIn("insufficient_evidence", text)
        self.assertNotIn(CLAIM, text)
        code, text = self.cli()
        self.assertEqual(code, 0, text)
        self.assertIn(CLAIM, text)

    def test_invalid_file_stops_before_model(self):
        workspace = create_debug_workspace(self.plan_path, self.root)
        debug = workspace.injected_plan_dir / "plan.json"
        cases = [
            dict(extra=True), dict(session=1), dict(page=" "), dict(url="file:///test"),
            dict(url="https://user@offline.invalid/"), dict(checks=[]),
            dict(checks=self.spec["checks"] * 2), dict(checks=[dict(selector="#total", text=100)]),
            dict(checks=[dict(selector="#total", text="100", optional=True)]),
            dict(plan_path=str(debug)), dict(plan_path=str(self.root / "missing.json")),
        ]
        raw = json.dumps(self.spec)
        for data in [raw[:-1] + ', "session": "other"}', *(json.dumps(dict(self.spec, **c)) for c in cases)]:
            with self.subTest(data=data):
                self.path.write_text(data, encoding="utf8")
                code, text = self.cli("--acceptance-file", str(self.path), "--json")
                self.assertEqual(code, 1, text)
                self.assertTrue(json.loads(text)["error"])
                self.assertFalse(self.sent)

    def blocked(self, *calls, runs=0):
        self.replies = [*calls, CLAIM]
        agent = self.terminal()
        result = agent.ask_once(TASK, acceptance_file=self.path)
        self.assertFalse(result["pending_approval"])
        summary = result["acceptance"]
        self.assertEqual(summary["scope"], "turn")
        self.assertEqual(summary["verdict"], "blocked", result)
        self.assertEqual(len(self.sent), len(calls))
        self.assertEqual(len(list(self.root.glob("plans/*/output/*/state.json"))), runs)
        return summary

    def test_approval_batch_cannot_resume(self):
        self.blocked(self.review, [APPROVE, self.run_call])
        reopened = self.terminal()
        self.assertFalse(reopened._current_interrupts())
        with unittest.mock.patch.object(reopened, "_resume_agent") as resume:
            reopened.do_reject("reject")
            resume.assert_not_called()
        calls = [call["name"] for msg in reopened._current_messages()
                 for call in getattr(msg, "tool_calls", [])]
        self.assertEqual(calls, ["review_plan_quality"])
        self.assertEqual(reopened.ask_once("continue")["assistant_message"], CLAIM)
        self.assertFalse(list(self.root.glob("plans/*/output/*/state.json")))

    def test_parallel_runs(self):
        self.blocked(self.review, [self.run_call, self.run_call])

    def test_disabled_tool(self):
        self.blocked(APPROVE)

    def test_invalid_arguments(self):
        self.blocked(("validate_plan", {}))

    def test_review_required_this_turn(self):
        self.replies = [self.review, CLAIM]
        agent = self.terminal()
        first = agent.ask_once(TASK, acceptance_file=self.path)
        self.assertEqual(first["acceptance"]["verdict"], "insufficient_evidence")
        self.sent.clear()
        self.blocked(self.run_call)

    def test_other_existing_plan(self):
        other = self.plan_path.parent.parent / "other/plan.json"
        other.parent.mkdir()
        other.write_text(json.dumps(self.plan), encoding="utf8")
        self.blocked(self.review, ("run_plan", dict(plan_path=str(other))))

    def test_variable_overrides(self):
        self.blocked(self.review, ("run_plan", dict(self.run_call[1], variable_overrides={"total": "100"})))

    def test_changed_signature(self):
        self.change_plan = True
        self.blocked(self.review, self.run_call)
        self.assertEqual(json.loads(self.plan_path.read_text(encoding="utf8"))["steps"][0]["message"], "changed")

    def test_second_run_does_not_replace_snapshot(self):
        summary = self.blocked(self.review, self.run_call, self.run_call, runs=1)
        report = json.loads(Path(summary["report_path"]).read_text(encoding="utf8"))
        self.assertEqual(report["scope"], "run")
        self.assertEqual(report["run_id"], summary["run_id"])
        self.assertEqual(report["verdict"], "insufficient_evidence")

    def test_stream_error_after_run(self):
        self.replies = [self.review, self.run_call, "disconnect"]
        code, text = self.cli("--acceptance-file", str(self.path), "--json")
        self.assertEqual(code, 1, text)
        result = json.loads(text)
        self.assertIn("offline stream interrupted", result["error"])
        self.assertNotIn("acceptance", result)
        report, = self.plan_path.parent.glob("output/*/acceptance.json")
        self.assertEqual(json.loads(report.read_text(encoding="utf8"))["scope"], "run")


if __name__ == "__main__":
    unittest.main()
