"""Model-side references through real LangGraph requests and isolated plan files."""
import json
from pathlib import Path
import unittest

import test_work_plan_progress as batches
import test_terminal_requests as support
from ai_automate_contro.ai.run_recovery import latest_for_source


def schema(body, name):
    tool = next(t["function"] for t in body["tools"] if t["function"]["name"] == name)
    return tool["parameters"]["properties"]["plan_path"]


def ref(body, name="validate_plan"):
    value, = schema(body, name)["anyOf"][1]["properties"]["ref"]["enum"]
    return {"ref": value}


class References(unittest.TestCase):
    terminal = support.TerminalRequests.terminal

    def setUp(self):
        support.TerminalRequests.setUp(self)
        self.plan_path = self.plan_path.resolve()
        self.plan["steps"] = [{"action": "print", "message": "offline"}]
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        self.agent = self.terminal()
        self.path = dict(plan_path=str(self.plan_path))
        self.validate = ("validate_plan", self.path)
        self.groups = ("select_tool_groups", dict(groups=["plan", "execution", "evidence"]))

    def send(self, request, **kwargs):
        if callable(self.replies[0]):
            self.replies[0] = self.replies[0](json.loads(request.content))
        return batches.WorkPlanProgress.send(self, request, **kwargs)

    def ask(self, *calls):
        self.replies = [*calls, "done"]
        self.agent.ask_once("打印 offline")
        self.assertFalse(self.replies)
        return json.loads(self.sent[-1]["messages"][-1]["content"])

    def test_current_example_matches_request(self):
        marker = "当前入口参数示例"
        def check(body):
            system = body["messages"][0]["content"]
            example = json.dumps({"plan_path": ref(body)}, separators=(",", ":"))
            self.assertIn(example, system)
            self.assertEqual(system.count(marker), 1)
            preview = self.agent.summary_middleware.request_inputs
            self.assertIn(example, preview(self.agent._context_state())[0].content)
            self.assertNotIn(marker, preview({"active_tool_groups": []})[0].content)
            return "select_tool_groups", {"groups": []}
        self.ask(self.groups, self.validate, check)
        self.assertNotIn(marker, self.sent[-1]["messages"][0]["content"])
        self.ask(self.groups)
        self.assertNotIn(marker, self.sent[-1]["messages"][0]["content"])

    def test_progress_gate_and_ledger(self):
        work = support.work_plan("打印 offline", "校验", "复查与运行")
        work[1]["items"][0]["complete_on"] = dict(self.path, tool="validate_plan")
        def check(body):
            self.assertNotIn("anyOf", schema(body, "write_plan_package_file"))
            return "validate_plan", dict(plan_path=ref(body))
        result = self.ask(work, self.groups, ("read_plan_package", self.path), check,
                          lambda b: ("review_plan_quality", dict(plan_path=ref(b), user_request="打印 offline")),
                          lambda b: ("run_plan", dict(plan_path=ref(b, "run_plan"))))
        self.assertTrue(result["ok"], result)
        self.assertEqual(Path(result["result"]["plan_path"]), self.plan_path)
        record = latest_for_source(self.root, self.plan_path)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(Path(record["entry"]), self.plan_path)
        self.assertEqual(self.agent._work_plan_state()["items"][0]["status"], "completed")
        raw = self.sent[-1]["messages"][-2]["tool_calls"][0]["function"]["arguments"]
        self.assertIn("ref", json.loads(raw)["plan_path"])

    def test_evidence_tools_share_current_reference(self):
        self.plan["steps"] = [dict(action="write", type="text", path="a.txt", value="done")]
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")
        report, listing, read = "read_latest_run_report", "list_output_artifacts", "read_output_artifact"
        def check(body):
            token = ref(body, read)
            self.assertEqual(ref(body, listing), token)
            self.assertEqual(ref(body, report), token)
            self.assertNotIn("anyOf", schema(body, "read_latest_run_state"))
            return report, dict(plan_path=token)
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate,
                          ("review_plan_quality", dict(self.path, user_request="写入 a.txt")),
                          ("run_plan", self.path), ("select_tool_groups", dict(groups=["evidence"])),
                          check, lambda b: (listing, dict(plan_path=ref(b, listing), filter_text="a.txt", limit=1)),
                          lambda b: (read, dict(plan_path=ref(b, read), relative_path="text/a.txt")))
        run = json.loads(self.sent[-5]["messages"][-1]["content"])
        self.assertEqual(run["write_receipts"], {
            "items": [dict(type="text", relative_path="text/a.txt", append=False)], "truncated": False,
        })
        report_result, files = [json.loads(b["messages"][-1]["content"]) for b in self.sent[-3:-1]]
        record = latest_for_source(self.root, self.plan_path)
        self.assertEqual(Path(report_result["path"]), Path(record["output_dir"]) / "report.md")
        self.assertTrue(report_result["ok"])
        self.assertEqual(files["requested_limit"], 1)
        artifact, = files["artifacts"]
        self.assertEqual(Path(artifact["path"]), self.plan_path.parent / "output/text/a.txt")
        self.assertEqual(result["content"], "done")

    def test_evidence_reference_rejection_and_correction(self):
        report, listing = "read_latest_run_report", "list_output_artifacts"
        def mixed(body):
            return [(report, dict(plan_path=json.dumps(ref(body)))), (listing, dict(plan_path=ref(body)))]
        def retry(body):
            for message in body["messages"][-2:]:
                self.assertFalse(json.loads(message["content"])["executed"])
            return listing, dict(plan_path=ref(body, listing))
        self.assertTrue(self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, mixed, retry)["ok"])
        def encoded(body):
            return listing, dict(plan_path=json.dumps(ref(body, listing)))
        def corrected(body):
            feedback = json.loads(body["messages"][-1]["content"])
            self.assertFalse(feedback["executed"])
            self.assertIn("JSON 字符串", feedback["error"])
            return listing, dict(plan_path=ref(body, listing))
        self.assertTrue(self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, encoded, corrected)["ok"])
        hidden = self.ask(self.groups, self.validate, ("select_tool_groups", dict(groups=["plan"])),
                          lambda b: (report, dict(plan_path=ref(b, "read_plan_package"))))
        self.assertFalse(hidden["executed"])
        def stale(body):
            token = ref(body, report)
            self.plan_path.write_bytes(self.plan_path.read_bytes() + b" ")
            return report, dict(plan_path=token)
        self.assertFalse(self.ask(self.groups, self.validate, stale)["executed"])

    def test_no_quality_bypass(self):
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate,
                          lambda b: ("run_plan", dict(plan_path=ref(b))))
        self.assertFalse(result["ok"])
        self.assertIn("review_plan_quality", result["error"])
        self.assertIsNone(latest_for_source(self.root, self.plan_path))

    def test_end_turn_and_switch(self):
        self.ask(self.groups, self.validate)
        old = ref(self.sent[-1])
        self.assertFalse(self.ask(("validate_plan", dict(plan_path=old)))["ok"])
        other = self.plan_path.parent.parent / "second/plan.json"
        other.parent.mkdir()
        other.write_bytes(self.plan_path.read_bytes())
        saved = []
        def switch(body):
            saved.append(ref(body))
            return "validate_plan", dict(plan_path=str(other))
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, switch,
                          lambda b: ("validate_plan", dict(plan_path=saved[0])))
        self.assertFalse(result["ok"])
        self.assertEqual(self.agent._context_state()["current_plan_path"], str(other))

    def test_failed_validation_cannot_issue_or_retain(self):
        missing = self.root / "missing/plan.json"
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate,
                          ("validate_plan", dict(plan_path=str(missing))))
        self.assertFalse(result["ok"])
        self.assertNotIn("anyOf", schema(self.sent[-1], "validate_plan"))

    def test_encoded_reference_requires_correction(self):
        def encoded(body):
            return "validate_plan", dict(plan_path=json.dumps(ref(body)))
        def retry(body):
            feedback = json.loads(body["messages"][-1]["content"])
            self.assertFalse(feedback["executed"])
            self.assertIn("JSON 字符串", feedback["error"])
            return "validate_plan", dict(plan_path=ref(body))
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, encoded, retry)
        self.assertTrue(result["ok"])
        self.assertIsNone(latest_for_source(self.root, self.plan_path))

    def test_revoked_encoded_reference(self):
        self.check_revoked(False)

    def test_revoked_encoded_batch(self):
        self.check_revoked(True)

    def check_revoked(self, mixed):
        from unittest.mock import patch
        from ai_automate_contro.ai import langgraph_tools, plan_quality
        name = "review_plan_quality"
        saved = {}
        dispatch = self.enterContext(patch.object(
            langgraph_tools, "call_ai_terminal_tool", wraps=langgraph_tools.call_ai_terminal_tool))
        paths = self.enterContext(patch.object(
            plan_quality, "resolve_plan_path", wraps=plan_quality.resolve_plan_path))

        def failed(body):
            token = ref(body, name)
            saved["encoded"] = json.dumps(token)
            return name, dict(plan_path=token, user_request="打印 offline", planned_output_path="wrong.txt")

        def stale(body):
            self.assertFalse(json.loads(body["messages"][-1]["content"])["ok"])
            self.assertNotIn("anyOf", schema(body, name))
            saved["count"] = dispatch.call_count
            call = name, dict(plan_path=saved["encoded"], user_request="打印 offline")
            return [call, self.validate] if mixed else call

        def retry(body):
            self.assertEqual(dispatch.call_count, saved["count"])
            kinds = ["invalid_arguments", "batch_rejected"] if mixed else ["invalid_arguments"]
            request, *results = body["messages"][-len(kinds)-1:]
            for call, msg, kind in zip(request["tool_calls"], results, kinds, strict=True):
                self.assertEqual(msg["tool_call_id"], call["id"])
                feedback = json.loads(msg["content"])
                self.assertIs(feedback["executed"], False)
                self.assertEqual(feedback["error_type"], kind)
            self.assertIn("完整路径", results[0]["content"])
            return name, dict(self.path, user_request="打印 offline")

        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, failed, stale, retry)
        self.assertTrue(result["ok"], result)
        self.assertNotIn(saved["encoded"], [c.args[0] for c in paths.call_args_list])
        self.assertEqual(dispatch.call_count, saved["count"] + 1)

    def test_shown_tokens_are_tool_and_turn_local(self):
        from threading import Event
        from unittest.mock import patch
        from ai_automate_contro.ai import plan_reference as refs
        from ai_automate_contro.ai.run_turn import RunTurn, current_turn

        path = str(self.plan_path)
        self.agent._runtime_context_state["current_plan_path"] = path
        call = {"name": "validate_plan", "args": {"plan_path": '{"ref":"12345678"}'}}
        for first in (True, False):
            turn = RunTurn(self.agent, Event())
            ctx = current_turn.set(turn)
            try:
                turn.plan_reference = refs.PlanReference(
                    self.agent.thread_id, path, refs._identity(self.plan_path), "12345678")
                _, preview = refs.offer(self.agent, self.agent.tools)
                self.assertIn(call["name"], preview[1])
                self.assertIs(refs.expand(self.agent, call, None), call)
                if first:
                    turn.shown_plan_refs.update({("run_plan", "12345678"), ("validate_plan", "87654321")})
                    self.assertIs(refs.expand(self.agent, call, None), call)
                    turn.shown_plan_refs.add(("validate_plan", "12345678"))
                    with self.assertRaisesRegex(ValueError, "完整路径"):
                        refs.expand(self.agent, call, None)
                    with patch.object(Path, "exists", return_value=True):
                        self.assertIs(refs.expand(self.agent, call, None), call)
            finally:
                current_turn.reset(ctx)
                turn.close(False)

    def test_literal_paths_are_preserved(self):
        from unittest.mock import patch
        from ai_automate_contro.ai.plan_reference import expand
        offered = (None, {"validate_plan"})
        call = {"name": "validate_plan", "args": {"plan_path": '{"ref":"12345678"}'}}
        with patch.object(Path, "exists", return_value=True):
            self.assertIs(expand(self.agent, call, offered), call)
        self.assertIs(expand(self.agent, call, None), call)
        call["args"]["plan_path"] = 'folder/{"ref":"12345678"}/plan.json'
        self.assertIs(expand(self.agent, call, offered), call)

    def test_encoded_batch_cannot_run(self):
        def batch(body):
            return [("run_plan", dict(plan_path=json.dumps(ref(body, "run_plan")))), self.validate]
        self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, batch)
        for msg in self.sent[-1]["messages"][-2:]:
            self.assertFalse(json.loads(msg["content"])["executed"])
        self.assertIsNone(latest_for_source(self.root, self.plan_path))

    def test_bad_reference_is_not_a_path(self):
        def malformed(body):
            token = ref(body)
            return "validate_plan", dict(plan_path=dict(token, path=str(self.plan_path)))
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, malformed)
        self.assertFalse(result["executed"])
        self.assertIn("短引用", result["error"])

    def test_rewrite_then_correct_stale_reference(self):
        entry = self.plan_path.parent.parent / "orders/plan.json"
        create = ("create_plan_package", dict(package_path=str(entry.parent), name="orders",
                                               automation_type="browser"))
        def write(**fields):
            steps = [
                dict(action="open_browser", name="orders", description="打开"),
                dict(action="navigate", type="goto", url="http://127.0.0.1/", description="访问", **fields),
            ]
            return "write_plan_package_file", dict(plan_path=str(entry), relative_path="plan.json",
                                                   json_value=dict(name="orders", automation_type="browser", steps=steps))

        tokens = []
        def validate(body):
            tokens.append(ref(body))
            return "validate_plan", dict(plan_path=tokens[0])

        def retry(body):
            return "validate_plan", dict(plan_path=ref(body))

        result = self.ask(support.REVIEW_AND_RUN, self.groups, create, write(), validate,
                          write(browser="orders"), validate, retry)
        self.assertNotEqual(*tokens)
        def receipt(i):
            return json.loads(self.sent[i]["messages"][-1]["content"])
        self.assertIn("browser", str(receipt(5)["errors"]))
        rejected = receipt(7)
        self.assertFalse(rejected["executed"])
        self.assertEqual(rejected["error_type"], "invalid_arguments")
        self.assertIn("核对目标", rejected["error"])
        self.assertIn("改写后", self.sent[6]["messages"][0]["content"])
        self.assertIn(json.dumps(tokens[1], separators=(",", ":")), self.sent[7]["messages"][0]["content"])
        self.assertEqual(ref(self.sent[7]), tokens[1])
        self.assertTrue(result["ok"], result)
        self.assertEqual(Path(result["plan_path"]), entry)
        self.assertIsNone(latest_for_source(self.root, entry))

    def test_file_replaced(self):
        def replace(body):
            token = ref(body)
            replacement = self.plan_path.with_suffix(".tmp")
            replacement.write_bytes(self.plan_path.read_bytes())
            replacement.replace(self.plan_path)
            return "validate_plan", dict(plan_path=token)
        self.assertFalse(self.ask(support.REVIEW_AND_RUN, self.groups, self.validate, replace)["ok"])
        self.assertNotIn("当前入口参数示例", self.sent[-1]["messages"][0]["content"])

    def test_mixed_batch_and_hidden_tool(self):
        result = self.ask(support.REVIEW_AND_RUN, self.groups, self.validate,
                          lambda b: [("validate_plan", dict(plan_path=ref(b))), self.validate])
        self.assertFalse(result["ok"])
        self.assertFalse(json.loads(self.sent[-1]["messages"][-2]["content"])["ok"])
        result = self.ask(support.REVIEW_AND_RUN, self.validate,
                          ("select_tool_groups", dict(groups=["plan"])),
                          lambda b: ("run_plan", dict(plan_path=ref(b, "read_plan_package"))))
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertIn("短引用", result["error"])
        self.assertIsNone(latest_for_source(self.root, self.plan_path))


if __name__ == "__main__":
    unittest.main()
