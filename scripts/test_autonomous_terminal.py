import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import probe_autonomous_terminal as p
from ai_automate_contro.ai import run_turn


class Tests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.trial = p.Trial(self.root, "http://127.0.0.1:12345/accounts", {"rows": [("x", 12)]})
        self.guard = p.Transport("isolated-test-only", self.trial)
        self.model = p.loop.ae.OfflineModel()
        self.guard.send = lambda c, r, **kw: self.model.send(r, **kw)

    def test_offline_terminal_with_native_arguments(self):
        self._exercise(False)

    def test_same_turn_diagnosis_binding(self):
        self._exercise(True)

    def test_short_reference_roundtrip(self):
        self._exercise(False, references=True)

    def _exercise(self, early, references=False):
        with p.loop.site() as (url, state):
            t = self.trial
            t.url, t.state = url, state
            path = dict(plan_path=str(t.path))
            work = dict(items=[dict(title="筛选", status="in_progress")])
            plan = dict(name="accounts", automation_type="browser", steps=[
                dict(action="open_browser", name="site", description="打开浏览器"),
                dict(action="navigate", type="goto", url=url, browser="site", description="访问页面"),
                dict(action="element", type="fill", selector="#account", value="active", browser="site",
                     description="筛选账户"),
                dict(action="extract", type="text", selector="#summary", output={"as": "total"},
                     browser="site", description="提取合计"),
                dict(action="write", type="text", value="{{total}}", path="total.txt", description="导出合计")])

            def plan_argument(name, default):
                if not references:
                    return default
                tools = self.model.requests[-1]["tools"]
                tool = next(t["function"] for t in tools if t["function"]["name"] == name)
                variants = tool["parameters"]["properties"]["plan_path"]["anyOf"]
                token, = variants[1]["properties"]["ref"]["enum"]
                argument = dict(plan_path={"ref": token})
                system = self.model.requests[-1]["messages"][0]["content"]
                self.assertIn(json.dumps(argument, separators=(",", ":")), system)
                self.assertIn("用户要求停止", system)
                self.assertIn("用户批准后", system)
                return argument

            def offline():
                yield "update_work_plan", dict(work, goal=dict(objective="筛选", acceptance=["导出合计"]))
                yield "select_tool_groups", dict(groups=["browser"])
                request = self.model.requests[-1]
                receipt = request["messages"][-1]
                self.assertEqual(receipt["tool_call_id"], "call_2")
                expected = ["select_tool_groups", "update_work_plan", "inspect_web_page"]
                self.assertEqual(json.loads(receipt["content"])["tools"], expected)
                self.assertEqual([t["function"]["name"] for t in request["tools"]], expected)
                yield "inspect_web_page", dict(url=url, wait_ms=0)
                yield "select_tool_groups", dict(groups=["plan", "execution"])
                yield "create_plan_package", dict(package_path=str(t.path.parent), name="accounts",
                                                  automation_type="browser")
                yield "write_plan_package_file", dict(path, relative_path="plan.json", json_value=plan)
                yield "validate_plan", plan_argument("validate_plan", path)
                yield "review_plan_quality", dict(plan_argument("review_plan_quality", path), user_request=f"在 {url} 将 Account 筛选为 active，提取页面合计原文到 total.txt。",
                                                  evidence_summary=f"inspect_web_page {url}")
                yield "run_plan", plan_argument("run_plan", path)
                failure = t.trace[-1]["result"]["latest_state"]["output_dir"]
                if not early:
                    yield "等待核实"
                    yield "update_work_plan", dict(work, progress={"status": "active"})
                yield "select_tool_groups", dict(groups=["debug", "evidence"])
                yield "analyze_latest_run_failure", dict(path, output_dir=failure)
                tools = self.model.requests[-1]["tools"]
                prepare = next(t["function"] for t in tools if t["function"]["name"] == "prepare_failure_debug_workspace")
                for term in ("analyze_latest_run_failure", "output_dir", "完整绝对路径", "relative_path"):
                    self.assertIn(term, prepare["description"])
                yield "prepare_failure_debug_workspace", dict(path, output_dir=failure)
                self.assertTrue(t.trace[-2]["result"]["ok"] and t.trace[-1]["result"]["ok"])
                guidance = " ".join(t.trace[-1]["result"]["recommended_next_actions"])
                for field in ("workspace.root", "propose_debug_fix", "validation.ok", "run_debug_plan"):
                    self.assertIn(field, guidance)
                if early:
                    yield "已提前准备"
                for field in ("failure_htmls", "failure_page_states"):
                    target = Path(p.loop.read(Path(failure) / "result.json")[field][0])
                    yield "read_output_artifact", dict(path, relative_path=target.relative_to(t.path.parent / "output").as_posix())
                    result = t.trace[-1]["result"]
                    self.assertEqual(Path(result["path"]), target)
                    self.assertTrue(result["content"])
                workspace = dict(workspace=str(t.workspace))
                with self.assertRaisesRegex(p.live.ProbeError, "unexpected override"):
                    t.allowed("propose_debug_fix", dict(workspace, apply=True, run_after_apply=True))
                yield "propose_debug_fix", dict(workspace, user_hint="Account", apply=True)
                yield "select_tool_groups", dict(groups=["execution", "debug", "evidence"])
                yield "review_plan_quality", dict(plan_path=str(t.workspace / "injected-plan"),
                    user_request=f"在 {url} 将 Account 筛选为 active，提取页面合计原文到 total.txt。",
                    evidence_summary=f"inspect_web_page {url}")
                self.assertTrue(t.trace[-1]["result"]["ok"], str(t.trace[-1]["result"])[:250])
                yield "run_debug_plan", workspace
                messages = self.model.requests[-1]["messages"]
                returned = json.loads(messages[-1]["content"])["result"]["plan_path"]
                self.assertEqual(Path(returned), t.workspace / "injected-plan/plan.json")
                self.assertIn(f"current_plan_path: {returned}", messages[0]["content"])
                entry = plan_argument("read_output_artifact", dict(plan_path=returned))
                yield "read_output_artifact", dict(entry, relative_path="text/total.txt")
                self.assertEqual(t.trace[-1]["result"]["content"].strip(), "total=42")
                yield "total=42"

            actions = offline()
            self.model.reply = lambda body: next(actions)
            with p.session(t, self.guard) as agent:
                if early:
                    with self.assertRaisesRegex(p.live.ProbeError, "premature diagnosis"):
                        p.exercise(agent, t)
                    self.assertFalse(t.resolved)
                    return
                p.exercise(agent, t)
            self.assertTrue((t.root / "report.json").exists())
            if references:
                bindings = [p.loop.read(file) for file in sorted(t.root.glob("reference-*.json"))]
                self.assertEqual([Path(b["plan_path"]) for b in bindings],
                                 [t.path] * 3 + [t.workspace / "injected-plan/plan.json"])
                self.assertNotEqual(bindings[0]["ref"], bindings[-1]["ref"])
                self.assertIsNone(t.expected_reference)
            messages = [m["content"] for m in self.model.requests[-1]["messages"] if m["role"] == "user"]
            self.assertEqual(messages[-1], p.loop.read(t.root / "followup.json"))
            self.assertEqual(messages[-1].splitlines()[1:], sorted(t.artifacts))
            record = p.loop.read(t.root / "tool-01.json")
            self.assertEqual(record["args"]["items"][0]["title"], "筛选")
            self.assertEqual(record["args"]["goal"]["objective"], "筛选")
            self.assertTrue(record["result"]["ok"])

    def test_dynamic(self):
        replies = iter([("select_tool_groups", {"groups": ["debug"]}), "ok"])
        self.model.reply = lambda body: next(replies)
        with p.session(self.trial, self.guard) as agent:
            self.assertEqual("ok", agent.ask_once("选择调试组")["assistant_message"])
        first, second = self.model.requests
        self.assertIs(first["parallel_tool_calls"], False)
        self.assertNotEqual(first["tools"], second["tools"])

    def test_payload(self):
        body = dict(model=p.live.MODEL, stream=True, parallel_tool_calls=False, max_completion_tokens=p.live.LIMIT, messages=[1], tools=[2])
        for key in ("messages", "tools", "parallel_tool_calls"):
            self.guard.expected = ([1], [2])
            with self.assertRaises(p.live.ProbeError):
                self.guard.check_body(dict(body, **{key: [0]}))
        with self.assertRaises(p.live.ProbeError):
            self.guard.check_body(body)

    def test_workspace_before_dispatch(self):
        replies = iter([("select_tool_groups", {"groups": ["debug"]}),
                        ("run_debug_plan", {"workspace": r"\\external\share"})])
        self.model.reply = lambda body: next(replies)
        with patch.object(run_turn, "debug_source") as read, patch.object(p.Trial, "verify_patch") as execute:
            with p.session(self.trial, self.guard) as agent, self.assertRaises(Exception):
                agent.ask_once("测试隔离")
            self.assertEqual(self.guard.failure, "outside workspace")
            read.assert_not_called()
            execute.assert_not_called()

    def test_dangerous(self):
        self.trial.inspected = True
        self.trial.original = b"frozen"
        for name, args in [
            ("write_plan_package_file", {}), ("propose_debug_fix", dict(run_after_apply=True)),
            ("inspect_web_page", dict(url="https://external.invalid")),
            ("run_plan", dict(plan_path="../other")), ("apply_debug_patch_after_approval", {})]:
            with self.assertRaises(p.live.ProbeError):
                self.trial.allowed(name, args)
        for step in [dict(action="command"), dict(action="open_browser", profile="outside"),
                     dict(action="open_browser", type=None), dict(action="open_browser", type="browser"),
                     dict(action="navigate", type="goto", url="file:///outside")]:
            with self.assertRaises(p.live.ProbeError):
                p.safe_plan(dict(name="accounts", automation_type="browser", steps=[step]), self.trial.url)

    def test_probe_rejects_unoffered_and_misbound_reference(self):
        from types import SimpleNamespace

        tool = dict(name="validate_plan", parameters=dict(properties=dict(plan_path={"type": "string"})))
        self.model.reply = lambda body: ("validate_plan", {"plan_path": {"ref": "test"}})
        self.guard.reference = SimpleNamespace(path=str(self.trial.path), token="test")

        def check():
            request = p.httpx.Request("POST", "https://example.invalid", json={"tools": [{"function": tool}]})
            self.guard.check_reply(request, self.model.send(request).content)

        with self.assertRaisesRegex(p.live.ProbeError, "unoffered"):
            check()
        tool["parameters"]["properties"]["plan_path"] = {
            "anyOf": [{"properties": {"ref": {"enum": ["test"]}}}]
        }
        self.guard.reference.path = str(self.root / "other/plan.json")
        with self.assertRaisesRegex(p.live.ProbeError, "outside plan"):
            check()
        self.guard.reference.path = str(self.trial.path)
        check()
        with self.assertRaisesRegex(p.live.ProbeError, "dispatch mismatch"):
            self.trial.invoke("validate_plan", self.fail, plan_path=str(self.trial.path.parent))
        self.model.reply = lambda body: ("validate_plan", dict(plan_path=str(self.trial.path)))
        check()
        self.assertIsNone(self.trial.expected_reference)

    def test_parallel_and_truncated(self):
        req = p.httpx.Request("POST", "https://example.invalid", json={"tools": []})
        self.model.reply = lambda body: ("run_plan", {})
        data = self.model.send(req).content
        for raw in (data[:-10], data.replace(b'"index": 0, "type"', b'"index": 1, "type"')):
            with self.assertRaises(p.live.ProbeError):
                self.guard.check_reply(req, raw)
        for raw in (data[:-10], data + b"data: [DONE]\n\n", data + b"data: unfinished"):
            with self.assertRaisesRegex(p.live.ProbeError, "terminator"):
                self.guard.check_reply(req, raw)
        first, rest = data.split(b"\n", 1)
        event = json.loads(first[6:])
        calls = event["choices"][0]["delta"]["tool_calls"]
        calls.append(dict(calls[0], index=1, id="parallel"))
        with self.assertRaisesRegex(p.live.ProbeError, "parallel"):
            self.guard.check_reply(req, b"data: " + json.dumps(event).encode() + b"\n" + rest)

        self.assertEqual(p.loop.read(self.root / "reply-02.json")["names"], ["run_plan", "run_plan"])

    def test_bound_reads_and_current_review(self):
        trial = self.trial
        trial.workspace = trial.path.parent / "output/debug/bound"
        injected = trial.workspace / "injected-plan"
        for location in (injected, injected / "plan.json"):
            for tool in ("read_plan_package", "validate_plan", "read_output_artifact"):
                trial.allowed(tool, dict(plan_path=str(location), relative_path="text/total.txt"))
                with self.assertRaisesRegex(p.live.ProbeError, "outside plan"):
                    trial.allowed(tool, dict(plan_path=str(location.parent / "other")))
            trial.inspected = True
            for tool in ("run_plan", "write_plan_package_file", "review_plan_quality"):
                with self.assertRaisesRegex(p.live.ProbeError, "outside plan"):
                    trial.allowed(tool, dict(plan_path=str(location)))
        with self.assertRaisesRegex(p.live.ProbeError, "outside action"):
            p.safe_plan(dict(name="accounts", automation_type="browser",
                             steps=[dict(action="wait", type="selector", selector="#account")]), trial.url)

        for trial.resolved, trial.fixed in ((False, True), (True, False)):
            with self.assertRaises(p.live.ProbeError):
                trial.allowed("review_plan_quality", dict(plan_path=str(injected)))
        trial.resolved = trial.fixed = True
        for location in (injected, injected / "plan.json"):
            trial.allowed("review_plan_quality", dict(plan_path=str(location)))
            for tool in ("run_plan", "write_plan_package_file"):
                with self.assertRaises(p.live.ProbeError):
                    trial.allowed(tool, dict(plan_path=str(location)))
            with self.assertRaises(p.live.ProbeError):
                trial.allowed("review_plan_quality", dict(plan_path=str(location), planned_output_path="outside"))
        with self.assertRaises(p.live.ProbeError):
            trial.allowed("review_plan_quality", dict(plan_path=str(injected.parent / "other")))

        trial.invoke("review_plan_quality", lambda **kw: '{"ok":false,"severity":"fail"}',
                     plan_path=str(injected))
        with self.assertRaisesRegex(p.live.ProbeError, "debug not ready"):
            trial.allowed("run_debug_plan", dict(workspace=str(trial.workspace)))

        def record(name, path=trial.path):
            return dict(name=name, args=dict(plan_path=str(path)), result=dict(ok=True))

        write = record("write_plan_package_file")
        validate = record("validate_plan", trial.path.parent)
        review = record("review_plan_quality")
        for trace in ([write, record("validate_plan", injected), review], [write, validate, write, review],
                      [write, review, validate], [write, validate, record("review_plan_quality", injected)],
                      [write, validate, review, write]):
            trial.trace = trace
            with self.assertRaisesRegex(p.live.ProbeError, "missing current"):
                trial.verify_review()
        trial.trace = [write, validate, review]
        trial.verify_review()

    def test_failure_identity(self):
        t = self.trial
        output = t.path.parent / "output/run-id"
        for name in ("analyze_latest_run_failure", "prepare_failure_debug_workspace"):
            t.failure_dir = None
            with self.assertRaises(p.live.ProbeError):
                t.allowed(name, {})
            t.failure_dir = output
            for path in ("", str(output.parent / "other"), "../outside"):
                with self.assertRaises(p.live.ProbeError):
                    t.allowed(name, dict(output_dir=path))
            t.allowed(name, dict(output_dir=None))
        t.fixed = True
        with self.assertRaisesRegex(p.live.ProbeError, "debug not ready"):
            t.allowed("run_debug_plan", {})
        t.entered = [t.path]
        state = dict(plan_path=str(t.path), output_dir=str(output), status="failed")
        with patch.object(p.loop, "RunJournal") as journal:
            journal.return_value.get.return_value = dict(run_id="id", status="running", decision=None,
                source=str(t.path), entry=str(t.path), output_dir=str(output.parent / "other"))
            with self.assertRaisesRegex(p.live.ProbeError, "unbound"):
                t.bind_failure(dict(latest_state=dict(ok=True, state=state, output_dir=str(output)),
                                    run_id="id", error="Locator.fill: Timeout"))

    def test_native_session_argument_repair(self):
        from test_acceptance_stream import change

        work = dict(items=[dict(title="检查", status="in_progress")],
                    goal=dict(objective="核实", acceptance=["现场可用"]))
        replies = iter([("update_work_plan", {}), ("update_work_plan", work), "ok"])
        self.model.reply = lambda body: next(replies)
        broken = '{"items":[{"title":"broken" "status":"pending"}]}'

        def damage(frames):
            frames[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] = broken

        def send(client, request, **kwargs):
            response = self.model.send(request, **kwargs)
            return change(response, damage) if len(self.model.requests) == 1 else response

        self.guard.send = send
        with p.session(self.trial, self.guard) as agent:
            self.assertEqual(agent.ask_once("核实")["assistant_message"], "ok")
        feedback = self.model.requests[1]["messages"][-1]
        self.assertEqual(feedback["tool_call_id"], "call_1")
        self.assertFalse(json.loads(feedback["content"])["executed"])
        self.assertEqual(json.loads(feedback["content"])["raw_arguments"], broken)
        self.assertEqual(json.loads(feedback["content"])["error_type"], "invalid_json")
        only, = self.trial.trace
        self.assertEqual(only["args"]["items"][0]["title"], "检查")
        req = p.httpx.Request("POST", "https://example.invalid",
                             json={"tools": [{"function": {"name": "update_work_plan"}}]})
        self.model.reply = lambda body: ("update_work_plan", {})
        broken = '{"items":[],"items":[]}'
        with self.assertRaisesRegex(ValueError, "重复 JSON"):
            self.guard.check_reply(req, change(self.model.send(req), damage).content)
        broken = '{"items":'
        for name in ("run_plan", "update_work_plan"):
            if name == "update_work_plan":
                self.trial.entered.append(self.trial.path)
            req = p.httpx.Request("POST", "https://example.invalid", json={"tools": [{"function": {"name": name}}]})
            self.model.reply = lambda body: (name, {})
            with self.assertRaises(json.JSONDecodeError):
                self.guard.check_reply(req, change(self.model.send(req), damage).content)

    def test_exact_failure_artifact(self):
        t = self.trial
        output = t.path.parent / "output"
        t.failure_dir = output / "run"
        t.workspace = output / "debug/work"
        html = t.failure_dir / "failure-html/page.html"
        html.parent.mkdir(parents=True)
        html.write_text("own")
        args = dict(plan_path=str(t.path), relative_path="run/failure-html/page.html")
        t.artifacts = {args["relative_path"]: html}
        with self.assertRaises(p.live.ProbeError):
            t.allowed("read_output_artifact", args)
        t.resolved = True
        t.allowed("read_output_artifact", args)
        for change in [dict(plan_path=str(t.workspace / "injected-plan")),
                       dict(relative_path="other/failure-html/page.html"), dict(relative_path="../page.html")]:
            with self.assertRaises(p.live.ProbeError):
                t.allowed("read_output_artifact", dict(args, **change))
        other = output / "failure-html/page.html"
        other.parent.mkdir()
        html.rename(other)
        with self.assertRaisesRegex(p.live.ProbeError, "outside artifact"):
            t.allowed("read_output_artifact", dict(args, relative_path="failure-html/page.html"))
        with self.assertRaises(FileNotFoundError):
            t.allowed("read_output_artifact", args)
        html.hardlink_to(other)
        with self.assertRaisesRegex(ValueError, "独立普通文件"):
            t.allowed("read_output_artifact", args)

    def test_false_success(self):
        path = self.root / "output/text/total.txt"
        path.parent.mkdir(parents=True)
        path.write_text("total=12")
        self.trial.pages = [[self.trial.url, "active", "total=12"]]
        p.verify_answer(self.trial, "total=12", self.root / "plan.json")
        with self.assertRaisesRegex(RuntimeError, "answer"):
            p.verify_answer(self.trial, "total=13", self.root / "plan.json")


if __name__ == "__main__":
    unittest.main()
