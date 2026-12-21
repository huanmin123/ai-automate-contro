"""Offline checks for browser fill input discovery and the terminal run gate."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import probe_fill_inputs as probe
import test_terminal_requests as support
from ai_automate_contro.ai import langgraph_tools, plan_tools
from ai_automate_contro.ai.plan_quality import required_fill_inputs, review_plan_quality_tool
from ai_automate_contro.ai.run_recovery import RunJournal


TASK = "填写本地表单的查询号和库区"
GAPS = [dict(step=3, name="query"), dict(step=4, name="zone")]


def fill(value, selector="#query"):
    return dict(action="element", type="fill", browser="test", selector=selector, value=value,
                description="填写查询号" if selector == "#query" else "填写库区")


class FillInputs(unittest.TestCase):
    terminal = support.TerminalRequests.terminal

    def setUp(self):
        support.TerminalRequests.setUp(self)
        page = self.plan_path.with_name("form.html")
        page.write_text('<input id="query"><input id="zone" value="initial">', encoding="utf8")
        self.plan["steps"] = [
            dict(action="open_browser", name="test", browser_type="chromium", headed=False,
                 description="启动本地表单测试浏览器"),
            dict(action="navigate", browser="test", type="goto", url=page.as_uri(), description="打开查询表单"),
            fill("{{ query }}"),
            fill("{{zone}}", "#zone"),
        ]
        self.save()
        self.review = ("review_plan_quality", dict(plan_path=str(self.plan_path), user_request=TASK))
        self.change_plan = False

    def save(self):
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf8")

    def send(self, request, **kwargs):
        if self.change_plan and isinstance(self.replies[0], tuple) and self.replies[0][0] == "run_plan":
            self.plan["name"] = "changed"
            self.save()
        return support.TerminalRequests.send(self, request, **kwargs)

    def test_review_uses_original_steps_and_preserves_severity(self):
        self.plan["steps"].append(dict(action="variable", type="set", name="query", value="later",
                                       description="在填写结束后设置查询号"))
        self.save()
        result = review_plan_quality_tool(self.root, **self.review[1])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["required_fill_inputs"], GAPS)
        self.assertIn("variable_overrides", str(result["uncertain_facts"]))
        self.plan["variables"] = dict(query="", zone="A")
        self.save()
        declared = review_plan_quality_tool(self.root, **self.review[1])
        self.assertNotIn("required_fill_inputs", declared)
        self.assertEqual(declared["severity"], result["severity"])

    def test_only_simple_unknown_roots_in_browser_main(self):
        steps = [fill("{{plan_dir}}"), fill("{{config}}"), fill("{{known}}"), fill("{{a.b}}"),
                 fill("prefix {{a}}"), fill("{{a}}{{b}}"), dict(action="wait"), fill("{{ query }}")]
        doc = dict(self.plan, steps=steps, variables={"known": ""})
        self.assertEqual(required_fill_inputs(doc, self.plan_path), [dict(step=8, name="query")])
        self.assertEqual(required_fill_inputs(doc, self.plan_path.parent / "sub-plans/child.json"), [])
        for modified in (dict(self.plan, automation_type="desktop"),
                         dict(self.plan, variables=[["query", "X"]])):
            self.assertEqual(required_fill_inputs(modified, self.plan_path), [])

    def test_stop_at_uncertain_steps_retaining_prior_gaps(self):
        for boundary in [dict(action="if", steps=[fill("{{nested}}")]), dict(action="run_sub_plan"),
                         dict(action="variable", type="set", name="query", value="later"),
                         *(dict(fill("{{maybe}}"), **{key: {}}) for key in ("trigger", "output", "platform_overrides"))]:
            with self.subTest(boundary=boundary):
                steps = self.plan["steps"][:3] + [boundary, fill("{{after}}")]
                self.assertEqual(required_fill_inputs(dict(self.plan, steps=steps), self.plan_path), GAPS[:1])

    def attempt(self, **options):
        run = ("run_plan", dict(plan_path=str(self.plan_path), **options))
        self.replies = [support.REVIEW_AND_RUN, self.review, run, "done"]
        self.terminal().ask_once(TASK)
        tool = self.sent[-1]["messages"][-1]
        self.assertEqual(tool["role"], "tool")
        return json.loads(tool["content"])

    def blocked(self, **options):
        with patch.object(langgraph_tools, "call_ai_terminal_tool", wraps=langgraph_tools.call_ai_terminal_tool) as dispatch:
            result = self.attempt(**options)
        self.assertFalse(result["ok"], result)
        self.assertNotIn("run_plan", [call.args[0] for call in dispatch.call_args_list])
        self.assertFalse(list(self.plan_path.parent.glob("output/*")))
        with closing(sqlite3.connect(RunJournal(self.root).path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
        return result["error"]

    def test_missing_all(self):
        error = self.blocked()
        for token in ("variable_overrides", "第 3 步 query", "第 4 步 zone"):
            self.assertIn(token, error)

    def test_partial_override(self):
        error = self.blocked(variable_overrides={"query": ""})
        self.assertIn("variable_overrides", error)
        self.assertIn("第 4 步 zone", error)
        self.assertNotIn("query", error)

    def test_changed_signature_precedes_input_check(self):
        self.change_plan = True
        self.assertIn("质量复查已失效", self.blocked())

    def test_complete_overrides_allow_empty_string(self):
        with patch.object(plan_tools, "execute_plan", wraps=plan_tools.execute_plan) as execute:
            result = self.attempt(variable_overrides={"query": "Q01", "zone": ""})
        self.assertTrue(result["ok"], result)
        execute.assert_called_once()
        directory = execute.call_args.kwargs["output_dir"]
        record = RunJournal(self.root).get(directory.name.split("-")[-1])
        self.assertEqual(record["status"], "completed")


class PairedRuns(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "pair"
        self.model = probe.ae.OfflineModel()
        self.model.reply = self.reply
        self.mode = "ok"
        self.auth = []

        def send(client, request, **kwargs):
            self.auth.append((request.headers["Authorization"], kwargs["follow_redirects"]))
            response = self.model.send(request, **kwargs)
            if self.mode == "cut":
                return httpx.Response(200, request=request, headers=response.headers,
                                      content=response.content.replace(b'"tool_calls"}', b'"length"}'))
            return response

        self.enterContext(patch.object(httpx.Client, "send", send))

    def reply(self, body):
        last = body["messages"][-1]
        if last["role"] == "user":
            task = json.loads(last["content"])
            shipment, zone = re.findall("OUT-[0-9a-f]+|Z-[0-9a-f]+", task["request"])
            if self.mode == "missing":
                return "no call"
            if self.mode == "old":
                shipment = "OUT-previous"
            if self.mode == "echo":
                return "canary-key"
            return "run_plan", dict(variable_overrides=dict(zone=zone, shipment=shipment))
        if self.mode == "duplicate":
            return "run_plan", {}
        if self.mode == "false_report":
            return "old receipt"
        return json.loads(last["content"])["receipt"]

    def test_local_input_schema_binding(self):
        from types import SimpleNamespace

        trial = SimpleNamespace(entry=self.root / "plan.json")
        call = dict(id="id", name="run_plan", args=dict(variable_overrides={"zone": "Z"}))
        self.assertEqual(probe.Trial.check_arguments(trial, [call]), {})
        self.assertNotIn("plan_path", call["args"])
        for calls in ([call, dict(call, id="other")], [dict(call, args={"variable_overrides": 1})],
                      [dict(call, args=dict(call["args"], unexpected=True))]):
            self.assertIn("id", probe.Trial.check_arguments(trial, calls))

    def test_business_pair(self):
        original = probe.ae.terminal.argument_errors
        report = probe.probe("canary-key", self.root)
        self.assertIs(probe.ae.terminal.argument_errors, original)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["baseline"]["failed_runs"], 1)
        self.assertEqual(report["experiment"]["failed_runs"], 0)
        self.assertEqual(report["experiment"]["submissions"], 1)
        self.assertEqual(self.auth, [("Bearer canary-key", False)] * 2)
        self.assertEqual(len(self.model.requests), 2)
        self.assertNotIn(str(self.root), str(self.model.requests))
        self.assertNotIn("canary-key", str(self.model.requests))
        self.assertNotIn("KeyError", str(self.model.requests))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"canary-key", path.read_bytes(), str(path))
        with self.assertRaises(FileExistsError):
            probe.probe("canary-key", self.root)

    def test_reject_wrong_inputs_and_frames_before_dispatch(self):
        for mode in ("old", "echo", "missing", "cut"):
            with self.subTest(mode=mode):
                self.mode = mode
                folder = self.root / mode
                report = probe.probe("canary-key", folder)
                self.assertFalse(report["ok"])
                self.assertIn("baseline", report)
                self.assertFalse((folder / "experiment/output").exists())
                self.assertFalse((folder / "execution.json").exists())
                self.assertNotIn("canary-key", str(report))

    def test_reject_repeat_and_wrong_report(self):
        for mode in ("duplicate", "false_report"):
            with self.subTest(mode=mode):
                self.mode = mode
                folder = self.root / mode
                report = probe.probe("canary-key", folder)
                self.assertFalse(report["ok"])
                self.assertTrue(probe.read(folder / "execution.json")["ok"])
                self.assertEqual(len(list(folder.glob("experiment/output/*/result.json"))), 1)
                self.assertEqual(probe.read(folder / "observed.json")["count"], "1")

    def test_no_history_or_diagnostics_outbound(self):
        self.root.mkdir()
        trial = probe.Trial(self.root)
        guard = probe.InputTransport("canary-key", trial)
        body = dict(model=probe.live.MODEL, temperature=0.2, stream=True, max_completion_tokens=probe.live.LIMIT,
                    tools=guard.schemas, messages=[dict(role="system", content=probe.PROMPT),
                                                  dict(role="user", content=guard.task)])
        guard.check_body(body)
        body["messages"].append(dict(role="assistant", content="historical context"))
        with self.assertRaises(probe.live.ProbeError):
            guard.check_body(body)
        self.assertEqual(self.auth, [])


if __name__ == "__main__":
    unittest.main()
