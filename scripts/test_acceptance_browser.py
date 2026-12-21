"""Exercise browser acceptance through the real terminal, offline SSE and loopback Chromium."""
from contextlib import redirect_stdout
from io import StringIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import unittest

import test_terminal_requests as offline
from ai_automate_contro.ai.run_recovery import RunJournal
from ai_automate_contro.app.cli import run_cli
from ai_automate_contro.engine.executor import execute_plan


TASK = "核验账户总额"
TOOLS = {"read_plan_package", "inspect_web_page", "validate_plan", "review_plan_quality", "run_plan"}


class AcceptanceBrowser(unittest.TestCase):
    send = offline.TerminalRequests.send

    def setUp(self):
        offline.TerminalRequests.setUp(self)
        self.plan_path = self.plan_path.resolve()
        self.agent = offline.TerminalRequests.terminal(self)
        self.html = '<div id="total">100</div>'
        fixture = self

        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                body = fixture.html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/account"
        self.plan["steps"] = [
            dict(action="open_browser", name="test", browser_type="chromium", headed=False),
            dict(action="navigate", browser="test", type="goto", url=self.url),
        ]
        self.file = self.root / "conditions.json"
        self.spec = dict(plan_path=str(self.plan_path), session="test", page="main", url=self.url,
                         checks=[dict(selector="#total", text="100")])

    def prepare(self):
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        self.file.write_text(json.dumps(self.spec), encoding="utf8")
        args = dict(plan_path=str(self.plan_path))
        self.replies = [
            ("inspect_web_page", dict(url=self.url, wait_ms=0)),
            ("validate_plan", args),
            ("review_plan_quality", dict(args, user_request=TASK, evidence_summary=f"inspect_web_page {self.url}")),
            ("run_plan", args),
            "验收通过",
        ]

    def ask(self):
        self.prepare()
        return self.agent.ask_once(TASK, acceptance_file=self.file)

    def test_cli_business_exit(self):
        for total, code, verdict in [("100", 0, "passed"), ("99", 1, "product_defect")]:
            with self.subTest(total=total):
                self.html = f'<div id="total">{total}</div>'
                self.prepare()
                output = StringIO()
                with redirect_stdout(output):
                    status = run_cli(self.root, ["ai", "ask", "--message", TASK, "--json",
                                                 "--acceptance-file", str(self.file)])
                self.assertEqual(status, code, output.getvalue())
                response = json.loads(output.getvalue())
                self.assertTrue(response["ok"])
                self.assertEqual(response["acceptance"]["verdict"], verdict)

    def test_evidence_changed_before_last_response(self):
        self.prepare()
        original = self.agent._invoke_agent_text

        def tamper(*args):
            result = original(*args)
            report, = self.plan_path.parent.glob("output/*/acceptance.json")
            self.assertEqual(json.loads(report.read_bytes())["verdict"], "passed")
            report.write_text("{}", encoding="utf8")
            return result

        with unittest.mock.patch.object(self.agent, "_invoke_agent_text", side_effect=tamper):
            response = self.agent.ask_once(TASK, acceptance_file=self.file)
        self.assertEqual(response["acceptance"]["verdict"], "insufficient_evidence")

    def check_run(self, verdict):
        start = len(self.sent)
        response = self.ask()
        turn = response["acceptance"]
        self.assertEqual(turn["scope"], "turn")
        self.assertEqual(turn["verdict"], verdict, turn)
        if verdict == "blocked":
            self.assertIn("已停止本轮执行", response["assistant_message"])
            self.assertEqual(self.replies, ["验收通过"])
        else:
            self.assertEqual(response["assistant_message"], "验收通过")
            self.assertFalse(self.replies)
        self.assertEqual(response["context_state"]["latest_web_inspection_final_url"], self.url)
        self.assertEqual(response["context_state"]["latest_plan_quality_review_signature"], turn["plan_signature"])
        for body in self.sent[start:]:
            self.assertEqual({tool["function"]["name"] for tool in body["tools"]}, TOOLS)
        path = Path(turn["report_path"])
        self.assertEqual(path.name, "acceptance.json")
        self.assertEqual(path.parent.parent, self.plan_path.parent / "output")
        self.assertTrue(path.parent.name.endswith("-" + turn["run_id"]))
        report = json.loads(path.read_text(encoding="utf8"))
        self.assertEqual(report["scope"], "run")
        self.assertEqual(report["conditions"], self.spec)
        self.assertEqual(report["task"], TASK)
        for key in ("run_id", "verdict", "thread_id", "turn_id", "plan_signature"):
            self.assertEqual(report[key], turn[key])
        return report

    def test_pass_with_previous_desktop_selection(self):
        self.replies = [("select_tool_groups", {"groups": ["desktop"]}), "ready"]
        self.agent.ask_once("准备桌面探测")
        self.assertEqual(self.agent._context_state()["active_tool_groups"], ["desktop"])
        report = self.check_run("passed")
        self.assertEqual(report["observed"]["checks"][0]["text"], "100")
        self.replies = ["done"]
        self.assertNotIn("acceptance", self.agent.ask_once("普通轮"))
        self.assertEqual(self.sent[-1]["tools"], self.sent[1]["tools"])

    def test_wrong_total(self):
        self.html = '<div id="total">1000</div>'
        report = self.check_run("product_defect")
        self.assertEqual(report["observed"]["checks"][0]["text"], "1000")
        result = Path(report["output_dir"]) / "result.json"
        self.assertEqual(json.loads(result.read_text(encoding="utf8"))["status"], "passed")

    def test_missing_evidence_overrides_mismatch(self):
        self.html = '<div id="total">99</div>'
        self.spec["checks"].append(dict(selector="#missing", text="private-expectation-287"))
        self.check_run("insufficient_evidence")
        self.assertNotIn("private-expectation-287", json.dumps(self.sent))

    def test_invisible(self):
        self.html = '<div id="total" hidden>100</div>'
        self.check_run("insufficient_evidence")

    def test_unresolved_run_blocks_new_acceptance(self):
        self.html = '<div id="total" hidden>100</div>'
        report = self.check_run("insufficient_evidence")
        pending, = RunJournal(self.root).pending()
        self.assertEqual(pending["run_id"], report["run_id"])
        self.html = '<div id="total">100</div>'
        self.assertEqual(self.ask()["acceptance"]["verdict"], "blocked")
        self.assertEqual(len(list(self.plan_path.parent.glob("output/*/result.json"))), 1)
        self.assertEqual(RunJournal(self.root).pending(), [pending])

    def test_duplicate(self):
        self.html *= 2
        self.check_run("insufficient_evidence")

    def test_different_final_url(self):
        self.plan["steps"][1]["url"] += "?other"
        report = self.check_run("insufficient_evidence")
        self.assertEqual(report["observed"]["url"], self.url + "?other")

    def test_manual_wait(self):
        self.plan["steps"].insert(0, dict(action="manual_confirm", prompt="请确认"))
        self.check_run("blocked")

    def test_action_failure(self):
        self.plan["steps"].append(dict(action="element", type="click", browser="test",
                                       selector="#missing", timeout_ms=300))
        self.check_run("automation_error")

    def test_wait_caught_by_trigger(self):
        self.plan["steps"].insert(0, dict(
            action="trigger", type="interval", every_seconds=1, run_immediately=True,
            max_runs=1, on_error="stop_trigger", steps=[dict(action="manual_confirm", prompt="请确认")],
        ))
        report = self.check_run("blocked")
        result = Path(report["output_dir"]) / "result.json"
        data = json.loads(result.read_bytes())
        self.assertEqual(data["status"], "stopped")
        log = result.with_name("run.log").read_text(encoding="utf8")
        self.assertIn("trigger", log)
        self.assertNotIn("open_browser", log)

    def test_post_run_inspection(self):
        config = self.plan_path.with_name("config.json")
        config.write_text('{"post_run_inspection":{"enabled":true}}', encoding="utf8")
        self.check_run("blocked")

    def test_inspection_without_callback(self):
        self.prepare()
        self.plan_path.with_name("config.json").write_text(
            '{"post_run_inspection":{"enabled":true}}', encoding="utf8")
        events = []
        result = execute_plan(self.plan, self.root, plan_path=self.plan_path,
                              run_event_handler=events.append, log_echo=False)
        self.assertEqual(result.status, "passed")
        self.assertIn("post-run inspection wait requested but no confirmation handler is available",
                      [event["message"] for event in events])

    def test_explicit_close_skips_inspection_but_observer_sees_empty_sessions(self):
        self.plan["steps"].append(dict(action="close_browser", browser="test"))
        self.prepare()
        self.plan_path.with_name("config.json").write_text(
            '{"post_run_inspection":{"enabled":true}}', encoding="utf8")
        observed = []
        result = execute_plan(self.plan, self.root, plan_path=self.plan_path,
                              inspection_confirmation_handler=self.fail,
                              browser_observation_handler=lambda state: observed.append(list(state.sessions)),
                              log_echo=False)
        self.assertEqual(result.status, "passed")
        self.assertEqual(observed, [[]])

    def test_page_is_observed_before_cleanup(self):
        self.prepare()
        observed = []

        def sample(state):
            page = state.require_session("test").require_page("main")
            observed.append((page, page.is_closed(), page.locator("#total").inner_text()))

        result = execute_plan(self.plan, self.root, plan_path=self.plan_path,
                              browser_observation_handler=sample, log_echo=False)
        self.assertEqual(result.status, "passed")
        (page, closed, text), = observed
        self.assertFalse(closed)
        self.assertEqual(text, "100")
        self.assertTrue(page.is_closed())


if __name__ == "__main__":
    unittest.main()
