"""Windows UIA acceptance through the real CLI and agent with offline SSE."""
from contextlib import closing, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_terminal_requests as offline
from ai_automate_contro.ai import acceptance_desktop, langgraph_tools
from ai_automate_contro.ai.acceptance import load_acceptance
from ai_automate_contro.app.cli import run_cli
from ai_automate_contro.engine.desktop.backends.native import NativeDesktopBackend
from ai_automate_contro.engine.desktop.run_protection import _PROCESS_DESKTOP_MUTEX


TASK = "读取桌面状态"
TEXT = "Ready-493"
LOCATOR = dict(automation_id="Status", control_type="Text")
WINDOW = dict(id=12345, pid=45678, title="private-title-273")
NODE = dict(LOCATOR, runtime_id="42.1337", depth=1, visible=True, text=TEXT)
SEMANTIC = dict(window_list=True, elements=True, get_text=True)
TOOLS = {"inspect_desktop", "validate_plan", "review_plan_quality", "run_plan"}


def sample(*nodes, **kwargs):
    result = dict(ok=True, window=dict(WINDOW, visible=True), count=len(nodes), total_count=len(nodes),
                  truncated=False, elements=list(nodes))
    return {**result, **kwargs}


class DesktopFixture(unittest.TestCase):
    send = offline.TerminalRequests.send

    def setUp(self):
        offline.TerminalRequests.setUp(self)
        self.plan_path = self.plan_path.resolve()
        self.file = self.root / "conditions.json"
        self.target = self.plan_path.parent / "output/json/status.json"
        self.plan_path.with_name("config.json").write_text(
            '{"failure_capture":{"desktop_screenshot":false}}', encoding="utf8")
        screenshot = self.enterContext(patch.object(NativeDesktopBackend, "screenshot", side_effect=AssertionError))
        self.addCleanup(screenshot.assert_not_called)
        self.prepare(WINDOW)

    def prepare(self, window):
        args = dict(plan_path=str(self.plan_path))
        self.spec = dict(args, session="main", window=window, export_check=dict(path=self.target.name),
                         checks=[dict(locator=LOCATOR, field="status", text=TEXT)])
        value = dict(window={key: "{{reading.window." + key + "}}" for key in window},
                     values=dict(status="{{reading.text}}"))
        self.plan.update(automation_type="desktop", steps=[
            dict(action="open_desktop", name="main", backend="native", request_permissions=False,
                 description="打开本机原生桌面会话"),
            dict(action="desktop_element", desktop="main", type="get_text", window_id=str(window["id"]),
                 title=window["title"], **LOCATOR, output={"as": "reading"}, description="读取指定窗口的状态文本"),
            dict(action="write", type="json", path=self.target.name, value=value,
                 description="导出窗口身份与状态文本"),
        ])
        self.replies = [
            ("inspect_desktop", dict(include_windows=False)),
            ("validate_plan", args),
            ("review_plan_quality", dict(args, user_request=TASK)),
            ("run_plan", args),
            "验收通过",
        ]
        self.save()

    def save(self):
        self.file.write_text(json.dumps(self.spec), encoding="utf8")
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")

    def cli(self, verdict, *, run_verdict=None):
        self.save()
        output = StringIO()
        with redirect_stdout(output):
            code = run_cli(self.root, ["ai", "ask", "--message", TASK, "--json",
                                       "--acceptance-file", str(self.file)])
        data = json.loads(output.getvalue())
        self.assertEqual(code, 0 if verdict == "passed" else 1, data)
        if verdict is None:
            self.assertTrue(data["error"])
            self.assertFalse(self.sent)
            return data
        turn = data["acceptance"]
        self.assertEqual(turn["scope"], "turn")
        self.assertEqual(turn["verdict"], verdict, turn)
        self.assertTrue(self.sent)
        for body in self.sent:
            self.assertEqual({t["function"]["name"] for t in body["tools"]}, TOOLS)
        if verdict == "blocked" and run_verdict is None:
            self.assertIsNone(turn["run_id"])
            self.assertFalse(list(self.plan_path.parent.glob("output/*/result.json")))
            return turn
        run_verdict = run_verdict or verdict
        messages = [json.loads(m["content"]) for m in self.sent[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(messages, [{"ok": True}] * 3 + [
            {"ok": run_verdict == "passed", "acceptance": {"verdict": run_verdict}}])
        path = Path(turn["report_path"])
        self.assertEqual(path.name, "acceptance.json")
        self.assertEqual(path.parent.parent, self.plan_path.parent / "output")
        report = json.loads(path.read_bytes())
        self.assertEqual(report["scope"], "run")
        self.assertEqual(report["verdict"], run_verdict)
        self.assertEqual(report["conditions"], self.spec)
        for key in ("run_id", "thread_id", "turn_id", "plan_signature"):
            self.assertEqual(report[key], turn[key])
        if run_verdict in ("passed", "product_defect"):
            for name in ("result.json", "state.json"):
                self.assertEqual(report["evidence_sha256"][name], sha256(path.with_name(name).read_bytes()).hexdigest())
        result = json.loads(path.with_name("result.json").read_bytes())
        self.assertEqual(result["status"], "failed" if verdict == "automation_error" else "passed")
        self.assertFalse(result.get("failure_desktop_screenshots"))
        return report


class DesktopConditions(DesktopFixture):
    def test_unsupported_platform_stops_before_model(self):
        with patch.object(acceptance_desktop, "sys", SimpleNamespace(platform="darwin")):
            self.assertIn("Windows", self.cli(None)["error"])

    def test_invalid_conditions_stop_before_model(self):
        check, = self.spec["checks"]
        original = self.spec
        cases = [
            dict(window=dict(WINDOW, pid=True)), dict(window=dict(WINDOW, id=0)),
            dict(window=dict(WINDOW, title=" ")), dict(export_check=dict(path="../status.json")),
            dict(page="main"), dict(checks=[]), dict(checks=[dict(check, locator=dict(control_type="Text"))]),
            dict(checks=[dict(check, locator=dict(control_type="Text", runtime_id="element:1"))]),
            dict(checks=[check, dict(check, field="other")]),
            dict(checks=[check, dict(check, locator=dict(LOCATOR, automation_id="Other"))]),
        ]
        with patch.object(acceptance_desktop, "sys", SimpleNamespace(platform="win32")):
            for change in cases:
                with self.subTest(change=change):
                    self.spec = dict(original, **change)
                    self.cli(None)

    def observe(self, payload, *, current=None, after=None, exported=None):
        with patch.object(acceptance_desktop, "sys", SimpleNamespace(platform="win32")):
            case = load_acceptance(self.spec, TASK, "thread", "turn")
        visible = dict(WINDOW, visible=True)
        backend = Mock(last_window_list_error="")
        backend.list_windows.side_effect = [[visible], [after or visible]]
        backend.list_elements.return_value = payload
        state = Mock()
        state.require_desktop_session.return_value = SimpleNamespace(
            backend=backend, platform="windows", backend_name="native", current_window=current or visible)
        case.observe(state)
        state.require_desktop_session.assert_called_once_with("main")
        case.observed = dict(case.observed or {}, file=exported or dict(window=WINDOW, values=dict(status=TEXT)))
        return case._compare()[0]

    def test_reject_incomplete_or_ambiguous_sample(self):
        extra = dict(NODE, automation_id="Other")
        cases = [
            sample(), sample(NODE, truncated=True), sample(NODE, fallback_used=True),
            sample(NODE, total_count=2), sample(NODE, count=0), sample(dict(NODE, depth=6)),
            sample(NODE, *(dict(extra, runtime_id=str(i)) for i in range(199))),
            sample(NODE, dict(NODE, runtime_id="42.2")), sample(NODE, extra),
            sample(dict(NODE, runtime_id="element:1")), sample(dict(NODE, control_type="Edit")),
            sample(dict(NODE, visible=False)), sample(dict(NODE, text=None)), sample(extra),
        ]
        for index, payload in enumerate(cases):
            with self.subTest(index=index):
                self.assertEqual(self.observe(payload), "insufficient_evidence")

    def test_same_title_wrong_session_sample_or_final_identity(self):
        wrong = dict(WINDOW, visible=True, pid=999)
        for verdict in (self.observe(sample(NODE), current=wrong), self.observe(sample(NODE, window=wrong)),
                        self.observe(sample(NODE), after=wrong)):
            self.assertEqual(verdict, "insufficient_evidence")

    def test_runtime_id_cannot_reuse_same_node(self):
        check = dict(locator=dict(runtime_id=NODE["runtime_id"], control_type="Text"), field="status", text=TEXT)
        self.spec["checks"] = [check]
        self.assertEqual(self.observe(sample(NODE)), "passed")
        self.spec["checks"].append(dict(check, locator=LOCATOR, field="alias"))
        exported = dict(window=WINDOW, values=dict(status=TEXT, alias=TEXT))
        self.assertEqual(self.observe(sample(NODE), exported=exported), "insufficient_evidence")

    def test_bad_export_shape_or_window_precedes_mismatch(self):
        for exported in [dict(window=dict(WINDOW, id=456), values=dict(status=TEXT)),
                         dict(window=WINDOW, values=dict(status=42)),
                         dict(window=WINDOW, values=dict(status=TEXT, extra=TEXT))]:
            with self.subTest(exported=exported):
                self.assertEqual(self.observe(sample(dict(NODE, text="wrong")), exported=exported),
                                 "insufficient_evidence")


@unittest.skipUnless(sys.platform == "win32", "Windows desktop execution")
class DesktopTerminal(DesktopFixture):
    def setUp(self):
        super().setUp()
        window = dict(WINDOW, visible=True)
        self.probe = self.enterContext(patch.object(NativeDesktopBackend, "probe", return_value=dict(
            capability_matrix=dict(capabilities=dict(semantic=SEMANTIC.copy())))))
        self.windows = self.enterContext(patch.object(NativeDesktopBackend, "list_windows", return_value=[window]))
        self.read = self.enterContext(patch.object(NativeDesktopBackend, "get_element_text",
                                                  return_value=dict(ok=True, window=window, text=TEXT)))
        self.elements = self.enterContext(patch.object(NativeDesktopBackend, "list_elements",
                                                      return_value=sample(NODE)))
        self.enterContext(patch.object(NativeDesktopBackend, "snapshot", return_value={}))

    def test_order_and_forged_review_inputs(self):
        original = self.replies
        for index, change in [(0, None), (0, {"include_windows": True}), (1, None), (2, None),
                              (2, {"planned_output_path": "status.json"}), (2, {"evidence_summary": "forged"})]:
            with self.subTest(index=index, change=change):
                self.replies = original.copy()
                name, args = self.replies.pop(index)
                if change:
                    self.replies.insert(index, (name, dict(args, **change)))
                self.cli("blocked")
                self.read.assert_not_called()

    def test_capability_unavailable_blocks_before_run(self):
        self.probe.return_value["capability_matrix"]["capabilities"]["semantic"]["get_text"] = False
        self.cli("blocked")
        self.windows.assert_not_called()

    def test_preflight_rejects_same_title_wrong_pid(self):
        self.windows.return_value = [dict(WINDOW, pid=900, visible=True)]
        self.assertIn("PID", self.cli("blocked")["reason"])
        self.read.assert_not_called()

    def test_preflight_error_stays_local(self):
        self.windows.side_effect = RuntimeError("private-preflight-794")
        self.assertIn("private-preflight-794", self.cli("blocked")["reason"])
        self.assertNotIn("private-preflight-794", json.dumps(self.sent))
        self.assertFalse(self.replies)

    def test_validation_errors_stay_local(self):
        self.plan["steps"][1]["type"] = "invalid-reading-306"
        self.replies = self.replies[:2] + ["停止"]
        turn = self.cli("blocked")
        self.assertIn("invalid-reading-306", turn["reason"])
        self.assertIn("invalid-reading-306", json.dumps(turn["diagnostics"]["errors"]))
        self.assertNotIn("invalid-reading-306", json.dumps(self.sent))
        self.assertFalse(self.replies)
        self.read.assert_not_called()

    def test_quality_issues_stay_local(self):
        self.plan["steps"][1] = dict(action="close_desktop", desktop="main", description="关闭桌面会话")
        self.replies = self.replies[:3] + ["停止"]
        turn = self.cli("blocked")
        self.assertIn("missing_desktop_evidence_step", turn["reason"])
        self.assertIn("missing_desktop_evidence_step", [i["code"] for i in turn["diagnostics"]["issues"]])
        self.assertNotIn("missing_desktop_evidence_step", json.dumps(self.sent))
        self.assertFalse(self.replies)
        self.read.assert_not_called()

    def test_preflight_error_survives_another_call(self):
        self.windows.side_effect = RuntimeError("private-preflight-853")
        self.replies[-1] = self.replies[-2]
        turn = self.cli("blocked")
        self.assertEqual(turn["reason"], "private-preflight-853")
        self.assertNotIn("private-preflight-853", json.dumps(self.sent))
        self.windows.assert_called_once()
        self.read.assert_not_called()

    def test_repeat_run_blocks_turn_after_passing_run(self):
        self.replies.insert(-1, self.replies[-2])
        self.cli("blocked", run_verdict="passed")
        self.read.assert_called_once()

    def test_review_uses_task_and_current_probe_and_observes_under_mutex(self):
        self.replies[2][1]["user_request"] = "forged task"
        locks = []

        def observe(*args, **kwargs):
            locks.append(_PROCESS_DESKTOP_MUTEX.locked())
            return sample(NODE)

        self.elements.side_effect = observe
        with patch.object(langgraph_tools, "call_ai_terminal_tool", wraps=langgraph_tools.call_ai_terminal_tool) as call:
            self.cli("passed")
        self.assertEqual([c.args[0] for c in call.call_args_list],
                         ["inspect_desktop", "validate_plan", "review_plan_quality", "run_plan"])
        review = call.call_args_list[2].args[2]
        self.assertEqual(review["user_request"], TASK)
        self.assertEqual(review["_evidence_context"], {"latest_desktop_inspection_semantic": SEMANTIC})
        self.assertEqual(locks, [True])
        self.elements.assert_called_once_with(dict(window_id=str(WINDOW["id"]), title=WINDOW["title"]),
                                              max_depth=6, max_elements=200)
        self.assertNotIn(TEXT, json.dumps(self.sent))
        self.assertNotIn(WINDOW["title"], json.dumps(self.sent))

    def test_changed_window_after_run(self):
        self.elements.return_value["window"]["id"] += 1
        self.cli("insufficient_evidence")

    def test_observation_error_preserves_execution_and_export(self):
        self.elements.side_effect = RuntimeError("private-observation-945")
        report = self.cli("insufficient_evidence")
        self.assertIn("private-observation-945", report["reason"])
        self.assertEqual(report["observed"]["file"], dict(window=WINDOW, values=dict(status=TEXT)))
        self.assertNotIn("private-observation-945", json.dumps(self.sent))

    def test_previous_file_is_not_evidence(self):
        self.plan["steps"].pop()
        self.target.parent.mkdir(parents=True)
        self.target.write_text(json.dumps(dict(window=WINDOW, values=dict(status=TEXT))), encoding="utf8")
        self.assertIn("写入", self.cli("insufficient_evidence")["reason"])

    def test_identical_writes_are_ambiguous(self):
        self.plan["steps"].append(self.plan["steps"][-1].copy())
        self.assertIn("多次", self.cli("insufficient_evidence")["reason"])

    def test_independent_sample_catches_changed_text(self):
        self.elements.return_value = sample(dict(NODE, text="changed"))
        report = self.cli("product_defect")
        self.assertEqual(report["observed"]["values"], {"status": "changed"})
        self.assertEqual(report["observed"]["file"]["values"], {"status": TEXT})

    def test_wrong_output(self):
        self.plan["steps"][-1]["value"]["values"]["status"] = "changed"
        self.cli("product_defect")

    def test_automation_error_keeps_diagnostics_local(self):
        sentinel = "private-error-592"
        self.read.side_effect = RuntimeError(sentinel)
        self.windows.return_value.append(dict(WINDOW, id=2, title="private-near-match-981"))
        report = self.cli("automation_error")
        self.assertIn(sentinel, json.dumps(report))
        failure, = Path(report["output_dir"]).glob("failure-desktop-state/*.json")
        self.assertIn("private-near-match-981", failure.read_text(encoding="utf8"))
        self.assertNotIn(sentinel, json.dumps(self.sent))
        self.assertNotIn("private-near-match-981", json.dumps(self.sent))
        self.assertFalse(self.replies)


WINFORMS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$form = [System.Windows.Forms.Form]::new()
$form.Text = $env:TEST_FORM_TITLE
$form.ShowInTaskbar = $false
$label = [System.Windows.Forms.Label]::new()
$label.Name = 'Status'
$label.Text = 'Ready-493'
$label.AutoSize = $true
$form.Controls.Add($label)
$deadline = [DateTime]::UtcNow.AddSeconds(60)
$timer = [System.Windows.Forms.Timer]::new()
$timer.Interval = 100
$timer.Add_Tick({
    if ([DateTime]::UtcNow -ge $deadline -or [IO.File]::Exists($env:TEST_FORM_STOP)) {
        $form.Close()
    }
})
$timer.Start()
[System.Windows.Forms.Application]::Run($form)
$timer.Dispose()
$form.Dispose()
"""


@unittest.skipUnless(sys.platform == "win32", "Windows WinForms and UIA")
class DesktopWinForms(DesktopFixture):
    def test_native_cli_reads_and_verifies_own_window(self):
        title = f"Acceptance-{uuid4().hex}"
        stop = self.root / "stop"
        process = subprocess.Popen(
            ["pwsh.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", WINFORMS],
            cwd=self.root, env=dict(os.environ, TEST_FORM_TITLE=title, TEST_FORM_STOP=str(stop)),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            deadline = time.monotonic() + 15
            with closing(NativeDesktopBackend()) as backend:
                while time.monotonic() < deadline and process.poll() is None:
                    matches = [w for w in backend.list_windows() if w["title"] == title and
                               w["visible"] and w["pid"] == process.pid]
                    if matches:
                        break
                    time.sleep(0.1)
                else:
                    self.fail(f"WinForms window unavailable for pid={process.pid}, title={title}")
            window, = matches
            identity = dict(id=window["id"], pid=process.pid, title=title)
            self.prepare(identity)
            report = self.cli("passed")
            expected = dict(window=identity, values=dict(status=TEXT))
            self.assertEqual(report["observed"], dict(expected, file=expected))
            self.assertEqual(json.loads(self.target.read_bytes()), expected)
            self.assertEqual(report["evidence_sha256"]["json/status.json"], sha256(self.target.read_bytes()).hexdigest())
            self.assertIsNone(process.poll())
        except Exception as error:
            for path in self.plan_path.parent.glob("output/*/acceptance.json"):
                error.add_note(path.read_text(encoding="utf8"))
            raise
        finally:
            stop.touch()
            stdout, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stdout.decode("utf8", errors="replace"))


if __name__ == "__main__":
    unittest.main()
