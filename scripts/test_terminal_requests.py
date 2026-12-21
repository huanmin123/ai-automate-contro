"""Use real synchronous SDK and agent code against offline responses."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.terminal import AITerminal
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace
from ai_automate_contro.engine.executor import execute_plan
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Interrupt


def work_plan(objective: str, first_step: str, *steps: str):
    return "update_work_plan", {
        "goal": {"objective": objective, "acceptance": [objective]},
        "items": [{"title": first_step, "status": "in_progress"},
                  *({"title": title, "status": "pending"} for title in steps)],
    }


REVIEW_AND_RUN = work_plan("核实自动化运行结果", "复查质量", "运行并核实结果")


class TerminalRequests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan_path = self.root / "plans/test/plan.json"
        self.plan_path.parent.mkdir(parents=True)
        service = dict(base_url="http://offline.invalid/v1", model="test-model", api_key="offline-key",
                       response_format="plain", stream=True, stream_usage=True, max_retries=1)
        (self.root / "plans/config.json").write_text(json.dumps({"ai_services": {"default": service}}), encoding="utf8")
        (self.root / "plan.config").write_text('{"default_ai_config_dir":"plans"}', encoding="utf8")
        self.plan = {"name": "demo", "automation_type": "browser", "steps": [
            {"action": "ai", "type": "connectivity", "input": "probe", "output": {"as": "result"}}
        ]}
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        self.replies = []
        self.sent = []
        self.enterContext(patch.object(httpx.Client, "send", side_effect=self.send))

    def send(self, request, **kwargs):
        body = json.loads(request.content)
        self.sent.append(body)
        reply = self.replies.pop(0)
        if reply == 503:
            return httpx.Response(503, request=request, json={"error": {"message": "busy"}},
                                  headers={"retry-after-ms": "1"})
        if isinstance(reply, tuple):
            name, args = reply
            call = {"index": 0, "type": "function", "id": f"call_{len(self.sent)}",
                    "function": {"name": name, "arguments": json.dumps(args)}}
            delta = {"role": "assistant", "tool_calls": [call]}
        else:
            delta = {"role": "assistant", "content": reply}
        head = dict(id=f"resp_{len(self.sent)}", object="chat.completion.chunk", model="test-model", created=123)
        usage = dict(prompt_tokens=100, completion_tokens=10, total_tokens=110,
                     prompt_tokens_details={"cached_tokens": 40})
        tail = dict(head, choices=[], usage=usage)
        chunks = [dict(head, choices=[dict(index=0, delta=delta, finish_reason=None)]),
                  dict(head, choices=[dict(index=0, delta={}, finish_reason="tool_calls" if isinstance(reply, tuple) else "stop")]),
                  tail, tail]
        sse = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, request=request, content=sse, headers={"content-type": "text/event-stream"})

    def terminal(self):
        terminal = AITerminal(self.root, thread_id="offline")
        self.addCleanup(terminal.close)
        return terminal

    def assert_streams(self):
        self.assertTrue(self.sent)
        for body in self.sent:
            self.assertIs(body["stream"], True)
            self.assertNotIn("include_usage", body.get("stream_options", {}))

    def status(self, terminal):
        with patch.object(terminal, "_emit_system_output") as emit:
            terminal.do_status("")
        data = json.loads(emit.call_args.args[0])
        self.assertNotIn("usage", data)
        self.assertNotIn("usage", terminal.client_status_snapshot())
        return data

    def test_default_endpoint(self):
        path = self.root / "plans/config.json"
        config = json.loads(path.read_bytes())
        service = config["ai_services"]["default"]
        del service["base_url"], service["stream_usage"]
        path.write_text(json.dumps(config), encoding="utf8")
        # Restoring the entire environment drops unrelated empty values on Windows.
        for name in ("OPENAI_BASE_URL", "OPENAI_API_BASE"):
            if name in os.environ:
                self.addCleanup(os.environ.__setitem__, name, os.environ.pop(name))
        self.replies = ["hello"]
        self.assertEqual(self.terminal().ask_once("probe")["assistant_message"], "hello")
        self.assert_streams()
        self.assertFalse(list(self.root.rglob("ai-usage.sqlite")))

    def test_retry_and_restore_with_legacy_config(self):
        ledger = self.root / ".keygen/ai-usage.sqlite"
        ledger.parent.mkdir()
        ledger.write_bytes(b"historical data")
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            terminal = self.terminal()
            cold = self.status(terminal)
            self.assertEqual(cold["estimated_tokens"], 0)
            self.assertIsNone(cold["context_window"]["last_request"])
            self.replies = [503, "hello"]
            self.assertEqual(terminal.ask_once("probe")["assistant_message"], "hello")
            hot = self.status(terminal)
            self.assertGreater(hot["estimated_tokens"], 0)
            self.assertGreater(hot["context_window"]["last_request"]["total_tokens"], 0)
            self.assertEqual(self.status(self.terminal())["messages"], hot["messages"])
        for call in connect.call_args_list:
            self.assertNotIn(ledger.name, str(call))
        self.assertEqual(ledger.read_bytes(), b"historical data")
        self.assertEqual(len(self.sent), 2)
        self.assert_streams()

    def test_status_estimation_failure(self):
        terminal = self.terminal()
        self.replies = ["hello"]
        terminal.ask_once("probe")
        with patch("ai_automate_contro.ai.terminal_commands.count_ai_terminal_tokens", side_effect=ValueError):
            data = self.status(terminal)
        self.assertIsNone(data["estimated_tokens"])
        self.assertIsNone(data["context_window"]["estimated_usage_ratio"])

    def test_current_answer_preserves_whitespace(self):
        terminal = self.terminal()
        for text in ("上一轮已完成", "  原文\t\r\n", "\n", ""):
            with self.subTest(text=text):
                self.replies = [text]
                self.assertEqual(terminal.ask_once("probe")["assistant_message"], text)

    def test_no_answer_from_previous_turn(self):
        terminal = self.terminal()
        old = AIMessage(content="上一轮已完成")
        self.assertEqual(terminal._last_assistant_message([]), "")
        for last in (
            HumanMessage(content="新请求"),
            ToolMessage(content="result", tool_call_id="t"),
            AIMessage(content="计划中", tool_calls=[dict(name="tool", args={}, id="t")]),
            AIMessage(content="未执行", invalid_tool_calls=[dict(name="tool", args="{", id="t", error="bad")]),
        ):
            with self.subTest(last=last):
                self.assertEqual(terminal._last_assistant_message([old, last]), "")

    def test_interrupt_overrides_assistant_text(self):
        terminal = self.terminal()
        request = dict(name="apply_debug_patch_after_approval", args={"workspace": "unused"})
        state = {"messages": [AIMessage(content="还未确认")],
                 "__interrupt__": [Interrupt(value={"action_requests": [request]})]}
        with patch.object(terminal, "_invoke_agent_text", return_value=state):
            result = terminal.ask_once("probe")
        self.assertTrue(result["pending_approval"])
        self.assertEqual(result["approval_requests"], [request])
        self.assertEqual(result["assistant_message"], "")

    def test_reject_resumes_in_separate_turn(self):
        terminal = self.terminal()
        self.replies = ["上一轮已完成"]
        self.assertEqual(terminal.ask_once("first")["assistant_message"], "上一轮已完成")
        self.replies = [("apply_debug_patch_after_approval", {"workspace": "unused", "approved": True}), "rejected"]
        turns = []

        def record(request, **kwargs):
            turns.append(terminal._execution_turn_id())
            return self.send(request, **kwargs)

        with patch.object(httpx.Client, "send", side_effect=record):
            pending = terminal.ask_once("probe")
            self.assertTrue(pending["pending_approval"])
            self.assertTrue(pending["approval_requests"])
            self.assertEqual(pending["assistant_message"], "")
            self.assertEqual(turns, [terminal._request_turn_id])
            terminal.do_reject("do not apply")
        self.assertEqual(len(turns), 2)
        self.assertNotEqual(*turns)
        self.assertIsNone(terminal._resume_turn_id)
        self.assertFalse(terminal._current_interrupts())

    def plan_requests(self):
        self.assert_streams()
        sources = []
        for body in self.sent:
            if body.get("tools"):
                sources.append("main")
            else:
                payload = json.loads(body["messages"][-1]["content"])
                self.assertEqual(payload["input"], "probe")
                sources.append(payload["task_type"])
        return sources

    def test_debug_tool_attribution(self):
        terminal = self.terminal()
        workspace = str(create_debug_workspace(self.plan_path, self.root).root)
        second = self.root / "plans/other/plan.json"
        second.parent.mkdir()
        second.write_text(json.dumps(self.plan), encoding="utf8")
        other = str(create_debug_workspace(second, self.root).root)
        args = {"workspace": workspace}
        pong = '{"ok":true,"message":"pong"}'
        self.replies = [work_plan("核实两次调试结果", "运行调试副本", "修复并复跑另一副本"),
                        ("run_debug_plan", args), pong,
                        ("propose_debug_fix", dict(workspace=other, apply=True, run_after_apply=True)), pong, "ok"]

        # Substitute candidate selection and patching only. Use the injected debug runner.
        def selected(root, *, workspace, run_debug_plan, apply, run_after_apply, **kwargs):
            if apply and run_after_apply:
                return run_debug_plan(root, workspace=workspace, run_name="second")
            raise AssertionError("missing run_after_apply")

        with patch("ai_automate_contro.ai.debug_tools.propose_debug_fix_tool", side_effect=selected):
            self.assertEqual(terminal.ask_once("probe")["assistant_message"], "ok")
        self.assertEqual(self.plan_requests(), ["main", "main", "connectivity", "main", "connectivity", "main"])

    def test_summary_and_classification(self):
        term = self.terminal()
        self.replies = ["summary", '{"decision":"unclear"}', '{"intent":"feedback_or_correction"}']
        self.assertEqual(term.summary_middleware._create_summary_strict([HumanMessage(content="history")]), "summary")
        turn = term._begin_agent_turn("active")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(term.classify_wait_confirmation_reply, "a long phrase to classify").result()
            pool.submit(term.classify_active_turn_input, "a separate phrase to classify").result()
        term._finish_agent_turn(turn)
        summary, wait, active = self.sent
        self.assertIn("history", summary["messages"][-1]["content"])
        self.assertIn("a long phrase to classify", wait["messages"][-1]["content"])
        self.assertIn("a separate phrase to classify", active["messages"][-1]["content"])
        self.assert_streams()

    def test_controlled_and_tool_run(self):
        result_json = '{"ok":true,"message":"pong"}'
        self.replies = [result_json]
        result = execute_plan(self.plan, self.root, self.plan_path, log_echo=False)
        self.assertEqual(result.status, "passed")
        artifact = self.plan_path.parent / "output/ai/connectivity/result.json"
        chunks = json.loads(artifact.read_bytes())["raw_response"]["chunks"]
        self.assertEqual([chunk["usage"]["total_tokens"] for chunk in chunks if not chunk["choices"]], [110, 110])
        terminal = self.terminal()
        self.replies = [REVIEW_AND_RUN,
                        ("review_plan_quality", {"plan_path": str(self.plan_path), "user_request": "检查模型连通性"}),
                        ("run_plan", {"plan_path": str(self.plan_path)}), result_json, "ok"]
        self.assertEqual(terminal.ask_once("probe")["assistant_message"], "ok")
        self.assertEqual(self.plan_requests(), ["connectivity", "main", "main", "main", "connectivity", "main"])
        self.assertFalse(list(self.root.rglob("ai-usage.sqlite")))


if __name__ == "__main__":
    unittest.main()
