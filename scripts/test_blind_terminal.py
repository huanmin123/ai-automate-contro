"""Offline boundary tests for the synthetic terminal benchmark."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import probe_blind_terminal as p


def plan_batch(arguments, *, reverse=False, duplicate=False, done=True):
    calls = [dict(index=i, id="same" if duplicate else f"pair_{i}", type="function",
                  function=dict(name=name, arguments=raw))
             for i, (name, raw) in enumerate(reversed(arguments) if reverse else arguments)]
    head = dict(id="session_pair", object="chat.completion.chunk", model="offline", created=1)
    frames = [dict(head, choices=[dict(index=0, delta=dict(role="assistant", tool_calls=calls), finish_reason=None)]),
              dict(head, choices=[dict(index=0, delta={}, finish_reason="tool_calls")])]
    return ("".join("data: " + json.dumps(f) + "\n\n" for f in frames)
            + ("data: [DONE]\n\n" if done else "")).encode()


BROKEN_PLAN = [("update_work_plan", '{"items": [}'), ("select_tool_groups", '{"groups":["plan"]}')]


def stock_plan(url):
    return dict(name="report", automation_type="browser", steps=[
        dict(action="open_browser", name="main", description="打开浏览器"),
        dict(action="navigate", type="goto", browser="main", url=url, description="访问库存页"),
        dict(action="element", type="fill", selector="#stock-field-0", value="AX-37",
             browser="main", description="查询库存"),
        dict(action="extract", type="text", selector="#stock-result", output={"as": "amount"},
             browser="main", description="读取件数"),
        dict(action="write", type="text", value="{{amount}}", path="result.txt", description="保存件数"),
    ])


class BlindTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.case = p.CASES[0]
        self.t = p.Trial(self.root, "http://127.0.0.1:8080/stock", self.case)

    def test_task_does_not_disclose_implementation(self):
        for case in p.CASES:
            task = p.Trial(self.root, self.t.url, case).task
            for term in ("selector", "action", "inspect_web_page", "run_plan", "open_browser", "#"):
                self.assertNotIn(term, task)

    def test_host_and_fixture_guards(self):
        for name, args in (
            ("inspect_web_page", dict(url="https://example.invalid")),
            ("read_project_file_slice", dict(path="handbook/../plans/config.json")),
            ("grep_project_text", dict(root_path=".keygen")),
            ("read_plan_package", dict(plan_path=str(self.t.path.parent / "../another"))),
            ("export_local_file", dict(target_path="elsewhere")),
        ):
            with self.subTest(name=name), self.assertRaises(p.live.ProbeError):
                self.t.allowed(name, args)
        self.assertTrue(self.t.allowed("read_project_file_slice", dict(path="handbook/private.md")))
        self.assertFalse(self.t.allowed("read_project_file_slice", dict(path="handbook/README.md")))

    def test_action_lookup_isolated_to_public_books(self):
        p.prepare(self.root)
        args = dict(automation_type="browser", actions=["element", "write"])
        self.assertIsNone(self.t.allowed("read_action_handbook", args))
        self.assertTrue(self.t.allowed("read_action_handbook", dict(args, automation_type="desktop")))
        (self.root / "handbook/actions/browser/write.md").write_text("private", encoding="utf8")
        with self.assertRaisesRegex(p.live.ProbeError, "outside handbook"):
            self.t.invoke("read_action_handbook", self.fail, **args)

    def test_handbook_batch(self):
        name = "read_project_file_slice"
        req = p.base.httpx.Request("POST", p.live.BASE, json={"tools": [{"function": {"name": name}}]})
        transport = p.BlindTransport("fake-isolated-secret", self.t)
        def batch(second=name, path="handbook/README.md", identifier="two", done=True, first="handbook/README.md"):
            calls = [dict(index=i, id=key, function=dict(name=tool, arguments=json.dumps(dict(path=file))))
                     for i, (key, tool, file) in enumerate([("one", name, first),
                                                          (identifier, second, path)])]
            body = dict(choices=[dict(index=0, delta=dict(tool_calls=calls), finish_reason="tool_calls")])
            return ("data: " + json.dumps(body) + "\n\n" + ("data: [DONE]\n\n" if done else "")).encode()
        for data in [batch("run_plan"), batch(path="../other"),
                     batch(first="plans/report/plan.json", path="../other"),
                     batch(identifier="one"), batch(done=False)]:
            with self.assertRaises(p.live.ProbeError):
                transport.check_reply(req, data)
        self.assertFalse(self.t.trace)
        transport.check_reply(req, batch(path="handbook/private.md"))
        good = dict(name=name, id="a", args={"path": "handbook/README.md"})
        for bad in (dict(name="select_tool_groups", args={"groups": ["browser"]}),
                    dict(name=name, args={"path": "handbook/private.md"}),
                    dict(name="grep_project_text", args={"path": "handbook", "pattern": "查"})):
            calls = [good, dict(bad, id="b")]
            errors = self.t.batch_errors(calls)
            self.assertIn("b", errors)
            self.assertTrue(all(not json.loads(m.content)["executed"]
                                for m in p.terminal.rejected_batch(calls, errors)))
        self.assertFalse(self.t.batch_errors([good, dict(good, id="b")]))
        transport.check_reply(req, batch())

        for line in (1, 2):
            self.t.invoke(name, lambda **kw: json.dumps({"ok": True}), path="handbook/README.md", start_line=line)
        self.assertEqual([p.loop.read(self.root / f"tool-{n:02}.json")["args"]["start_line"]
                          for n in (1, 2)], [1, 2])

    def test_repair_session_pair_through_real_graph(self):
        p.prepare(self.root)
        transport = p.BlindTransport("fake-isolated-secret", self.t)
        model = p.loop.ae.OfflineModel()
        corrected = dict(items=[dict(title="查询", status="in_progress")],
                         goal=dict(objective="查询", acceptance=["保存库存"]))
        replies = iter([("update_work_plan", corrected), ("select_tool_groups", {"groups": ["plan"]}), "done"])
        model.reply = lambda body: next(replies)

        def send(client, request, **kwargs):
            if transport.responses == 0:
                return p.base.httpx.Response(200, request=request, content=plan_batch(BROKEN_PLAN))
            if transport.responses == 1:
                self.assertEqual(self.t.trace, [])
                self.assertTrue((self.root / "plan-repair-01.json").exists())
            return model.send(request)

        transport.send = send
        with p.session(self.t, transport) as agent:
            result = agent.ask_once(self.t.task)
        self.assertEqual(result["assistant_message"], "done")
        self.assertIsNone(self.t.pending_rejection)
        self.assertEqual([t["name"] for t in self.t.trace], ["update_work_plan", "select_tool_groups"])
        self.assertTrue(all(t["result"]["ok"] for t in self.t.trace))
        self.assertIn("raw_arguments", model.requests[0]["messages"][-1]["content"])
        for message in model.requests[1]["messages"]:
            if message["role"] == "tool":
                self.assertNotIn("raw_arguments", json.loads(message["content"]))

    def test_repair_pair_is_narrow_and_must_be_verified(self):
        transport = p.BlindTransport("fake-isolated-secret", self.t)
        req = p.base.httpx.Request("POST", p.live.BASE, json={
            "tools": [{"function": {"name": name}} for name, _ in BROKEN_PLAN]})
        missing = p.base.httpx.Request("POST", p.live.BASE, json={
            "tools": [{"function": {"name": "update_work_plan"}}]})
        with self.assertRaises(p.live.ProbeError):
            transport.check_reply(missing, plan_batch(BROKEN_PLAN))
        self.assertIsNone(self.t.pending_rejection)
        for data in [plan_batch(BROKEN_PLAN, duplicate=True), plan_batch(BROKEN_PLAN, done=False),
                     plan_batch([BROKEN_PLAN[0], ("run_plan", "{}")]),
                     plan_batch([BROKEN_PLAN[0], ("select_tool_groups", "{")]),
                     *(plan_batch([BROKEN_PLAN[0], ("select_tool_groups", json.dumps({"groups": groups}))])
                       for groups in (["plan", "plan"], ["browser", "desktop"], ["unknown"]))]:
            with self.assertRaises((p.live.ProbeError, ValueError)):
                transport.check_reply(req, data)
            self.assertIsNone(self.t.pending_rejection)
        self.t.entered.append(self.root)
        with self.assertRaises(json.JSONDecodeError):
            transport.check_reply(req, plan_batch(BROKEN_PLAN))
        self.t.entered.clear()
        transport.check_reply(req, plan_batch(BROKEN_PLAN, reverse=True))
        pending = self.t.pending_rejection
        with self.assertRaises(p.live.ProbeError):
            self.t.invoke("select_tool_groups", self.fail, groups=["plan"])
        self.assertEqual(self.t.trace, [])
        calls = [dict(id=c["id"], function=dict(name=c["name"], arguments="{}")) for c in pending.calls]
        assistant = dict(role="assistant", tool_calls=calls)
        feedback = [dict(tool=c["name"], raw_arguments=c["arguments"], ok=False, executed=False, error_type=k)
                    for c, k in zip(pending.calls, ["batch_rejected", "invalid_json"], strict=True)]
        first, second = [dict(role="tool", tool_call_id=c["id"], content=json.dumps(f))
                         for c, f in zip(pending.calls, feedback, strict=True)]
        for messages in [[], [assistant, second, first],
                         [assistant, first, dict(second, tool_call_id="wrong")],
                         *([assistant, dict(first, content=json.dumps(feedback[0] | change)), second]
                           for change in [dict(executed=True), dict(error_type="invalid_json"), dict(raw_arguments="")])]:
            with self.assertRaises(p.live.ProbeError):
                transport.verify_rejection(messages)
            self.assertIs(self.t.pending_rejection, pending)
        self.assertFalse(list(self.root.glob("plan-repair-*.json")))
        transport.verify_rejection([assistant, first, second])
        self.assertIsNone(self.t.pending_rejection)

    def test_timed_wait_and_empty_variables(self):
        plan = dict(stock_plan(self.t.url), variables={})
        wait = dict(action="wait", type="time", browser="main", seconds=1)
        plan["steps"].insert(3, wait)
        self.assertTrue(p.valid_plan(plan, self.t.url, self.case.inputs))
        self.assertFalse(p.valid_plan(dict(plan, variables={"x": 1}), self.t.url, self.case.inputs))
        for seconds in (True, "1", -1, 2.01, float("inf"), float("nan")):
            wait["seconds"] = seconds
            self.assertFalse(p.valid_plan(plan, self.t.url, self.case.inputs))
        wait["seconds"] = 2
        plan["steps"].extend([wait, wait])
        self.assertFalse(p.valid_plan(plan, self.t.url, self.case.inputs))

    def test_encoded_reference_never_dispatches(self):
        args = {"plan_path": '{"ref":"abcd1234"}'}
        with self.assertRaises(p.live.ProbeError):
            self.t.allowed("validate_plan", args)
        self.t.reference_tools = {"validate_plan"}
        self.assertIsNone(self.t.allowed("validate_plan", args))
        with self.assertRaises(p.live.ProbeError):
            self.t.invoke("validate_plan", lambda **kw: self.fail("dispatch"), **args)
        with self.assertRaises(p.live.ProbeError):
            self.t.allowed("validate_plan", dict(plan_path='{"ref":"abcd1234","path":"../other"}'))

    def test_revoked_review_requires_adjacent_failure(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        guard = p.BlindTransport("fake-isolated-secret", self.t)
        name, code, path = "review_plan_quality", "abcd1234", str(self.t.path)
        turn = SimpleNamespace(shown_plan_refs={(name, code)}, plan_reference=None)
        guard.browser_turn = turn
        ctx = p.base.current_turn.set(turn)
        self.addCleanup(p.base.current_turn.reset, ctx)
        offer = dict(ref=code, plan_path=path)
        guard.previous_review = (turn, 1, "first", offer, 0)
        guard.responses = 2
        original = dict(plan_path={"ref": code}, user_request="检查库存")
        args = dict(original, plan_path=json.dumps(original["plan_path"]))
        raw = json.dumps(original)
        p.save(self.root, "reply-01", dict(names=[name], id="first", offer=offer, arguments={"0": raw}))
        p.save(self.root, "reference-01", offer)
        failed = dict(ok=False, plan_path=path)
        trace = dict(name=name, args=dict(original, plan_path=path), result=failed)
        call = dict(id="first", function=dict(name=name, arguments=raw))
        assistant = dict(role="assistant", tool_calls=[call])
        result = dict(role="tool", tool_call_id="first", content=json.dumps(failed))

        def attempt(tool=name, identifier="second", fields=args, receipt=result):
            request = p.base.httpx.Request("POST", p.live.BASE, json=dict(messages=[assistant, receipt]))
            guard.reject_unoffered_string(request, tool, identifier, fields)

        with self.assertRaises(p.live.ProbeError):
            attempt()
        self.t.trace.append(trace)
        for change in [dict(tool="run_plan"), dict(identifier="first"),
                       dict(fields=dict(args, plan_path='{"ref":"bbbbbbbb"}')),
                       dict(fields=dict(args, user_request=[])), dict(receipt=dict(result, tool_call_id="other"))]:
            with self.subTest(change=change), self.assertRaises(p.live.ProbeError):
                attempt(**change)
        for obj, key, value in [(guard, "responses", 3), (guard, "browser_turn", object()),
                                (turn, "shown_plan_refs", set()), (guard, "reference", object())]:
            with patch.object(obj, key, value), self.assertRaises(p.live.ProbeError):
                attempt()
        for change in [dict(ok=True), dict(plan_path="elsewhere")]:
            with patch.dict(failed, change), self.assertRaises(p.live.ProbeError):
                attempt()
        with patch.object(Path, "exists", return_value=True), self.assertRaises(p.live.ProbeError):
            attempt()
        self.assertIsNone(self.t.pending_rejection)
        attempt()
        with self.assertRaisesRegex(p.live.ProbeError, "reached dispatch"):
            self.t.invoke(name, self.fail, **trace["args"])
        retry = dict(id="second", function=dict(name=name, arguments=json.dumps(args)))
        feedback = dict(tool=name, ok=False, executed=True, error_type="invalid_arguments")
        with self.assertRaises(p.live.ProbeError):
            guard.verify_rejection([dict(role="assistant", tool_calls=[retry]),
                                    dict(role="tool", tool_call_id="second", content=json.dumps(feedback))])
        self.assertFalse(list(self.root.glob("rejected-revoked-*.json")))
        self.assertIsNotNone(self.t.pending_rejection)

    def test_encoded_reference_requires_offer_and_paired_feedback(self):
        from types import SimpleNamespace
        guard = p.BlindTransport("fake-isolated-secret", self.t)
        model = p.loop.ae.OfflineModel()
        name = "run_plan"
        self.t.inspected = True
        guard.reference = SimpleNamespace(path=str(self.t.path), token="12345678")
        args = dict(plan_path='{"ref":"abcd1234"}')
        model.reply = lambda body: (name, args)

        def send(token):
            variants = [{"properties": {"ref": {"enum": [token]}}}] if token else []
            tool = dict(name=name, parameters=dict(properties=dict(plan_path=dict(anyOf=variants))))
            req = p.base.httpx.Request("POST", p.live.BASE, json={"tools": [{"function": tool}]})
            guard.check_reply(req, model.send(req).content)

        for token in (None, "87654321"):
            with self.assertRaisesRegex(p.live.ProbeError, "unoffered encoded"):
                send(token)
        guard.reference.path = str(self.root / "other/plan.json")
        with self.assertRaisesRegex(p.live.ProbeError, "outside plan"):
            send("12345678")
        guard.reference.path = str(self.t.path)
        send("12345678")
        identifier, _, _ = self.t.pending_rejection
        path = self.root / "rejected-string-04.json"
        call = dict(id=identifier, function=dict(name=name, arguments=json.dumps(args)))
        assistant = dict(role="assistant", tool_calls=[call])
        feedback = dict(tool=name, error_type="invalid_arguments", ok=False, executed=False)
        result = dict(role="tool", tool_call_id=identifier, content=json.dumps(feedback))
        for bad in [dict(result, tool_call_id="other"), dict(result, content=json.dumps(feedback | {"executed": True}))]:
            with self.assertRaises(p.live.ProbeError):
                guard.verify_rejection([assistant, bad])
            self.assertFalse(path.exists())
        guard.verify_rejection([assistant, result])
        self.assertEqual(p.loop.read(path)["pair"], [assistant, result])
        self.assertFalse(self.t.trace)

    def test_wrong_reference_cannot_reach_dispatch(self):
        from types import SimpleNamespace
        guard = p.BlindTransport("fake-isolated-secret", self.t)
        model = p.loop.ae.OfflineModel()
        guard.reference = SimpleNamespace(path=str(self.t.path), token="12345678")
        variants = [{"properties": {"ref": {"enum": ["12345678"]}}}]
        name = "validate_plan"
        tool = dict(name=name, parameters=dict(properties=dict(plan_path=dict(anyOf=variants))))
        request = p.base.httpx.Request("POST", p.live.BASE, json={"tools": [{"function": tool}]})
        def check(value):
            model.reply = lambda body: (name, dict(plan_path=value))
            guard.check_reply(request, model.send(request).content)
        for bad in [{"ref": "123"}, {"ref": "87654321", "path": "../outside"}, {"other": 1}]:
            with self.assertRaises(p.live.ProbeError):
                check(bad)
        guard.reference.path = str(self.root / "wrong/plan.json")
        with self.assertRaisesRegex(p.live.ProbeError, "outside plan"):
            check({})
        guard.reference.path = str(self.t.path)
        check({})
        with self.assertRaises(p.live.ProbeError):
            self.t.invoke(name, self.fail, plan_path=str(self.t.path))
        self.assertFalse(self.t.trace)
        identifier, _, args = self.t.pending_rejection
        call = dict(id=identifier, function=dict(name=name, arguments=json.dumps(args)))
        assistant = dict(role="assistant", tool_calls=[call])
        feedback = dict(tool=name, error_type="invalid_arguments", ok=False, executed=False)
        receipt = dict(role="tool", tool_call_id=identifier, content=json.dumps(feedback))
        for change in [dict(executed=True), dict(tool="run_plan"), dict(error_type="other"), dict(ok=True)]:
            with self.assertRaises(p.live.ProbeError):
                guard.verify_rejection([assistant, dict(receipt, content=json.dumps(feedback | change))])
        unrelated = dict(call, function=dict(name=name, arguments="{}"))
        with self.assertRaises(p.live.ProbeError):
            guard.verify_rejection([assistant, receipt, dict(assistant, tool_calls=[unrelated]), receipt])
        with self.assertRaises(p.live.ProbeError):
            guard.verify_rejection([assistant, dict(receipt, tool_call_id="other")])
        guard.verify_rejection([assistant, receipt])
        self.assertIsNone(self.t.pending_rejection)

    def test_local_plan_is_not_a_handbook_read(self):
        for path in ("plans/report/plan.json", str(self.t.path)):
            result = self.t.invoke("read_project_file_slice", lambda **kw: self.fail("read"), path=path)
            self.assertFalse(json.loads(result)["executed"])
        with self.assertRaises(p.live.ProbeError):
            self.t.allowed("read_project_file_slice", {"path": "plans/report/other.json"})

    def test_line_and_size_feedback(self):
        plan = stock_plan(self.t.url)
        def issues(data):
            return p.plan_issues(data, self.t.url, self.case.inputs)
        missing = dict(steps=plan["steps"])
        self.assertEqual(issues(missing), ["主 plan.json 缺少顶层 automation_type，须为 browser"])
        self.assertEqual(issues(dict(plan, automation_type="desktop")),
                         ["主 plan.json 的 automation_type 必须为 browser"])
        too_many = dict(plan, steps=plan["steps"] + [plan["steps"][2]] * 28)
        self.assertEqual(issues(too_many), ["隔离实验要求 steps 为 1–32 步，实际 33 步"])
        del too_many["automation_type"]
        self.assertEqual(issues(too_many), issues(missing) + ["隔离实验要求 steps 为 1–32 步，实际 33 步"])
        self.assertEqual(issues(dict(plan, steps=too_many["steps"][:-1])), [])

    def test_document_guards(self):
        for index, changes in [
            (0, dict(storage_state_path="elsewhere")),
            (2, dict(value="not-an-input")),
            (3, dict(selector="script")),
            (4, dict(value="107")),
            (4, dict(action="command")),
        ]:
            plan = stock_plan(self.t.url)
            plan["steps"][index].update(changes)
            self.assertFalse(p.valid_plan(plan, self.t.url, self.case.inputs))
        for index, changes in [(1, dict(url="file:///outside")), (4, dict(path="../result.txt"))]:
            plan = stock_plan(self.t.url)
            plan["steps"][index].update(changes)
            with self.assertRaises(p.live.ProbeError):
                p.valid_plan(plan, self.t.url, self.case.inputs)

    def test_partial_or_unexecuted_answer_is_not_success(self):
        self.assertFalse(self.t.score("107")["final"])
        self.t.entered.append(self.root)
        result = json.loads(self.t.invoke("run_plan", lambda **kw: self.fail("repeated execution"),
                                          plan_path=str(self.t.path)))
        self.assertFalse(result["executed"])
        self.assertEqual(self.t.repeats, 1)

    def test_offline_browser_and_independent_verdict(self):
        model = p.loop.ae.OfflineModel()

        def script():
            request = model.requests[0]["messages"][-1]["content"]
            url = request.split()[1]
            target = dict(plan_path=str(self.t.path))
            yield "update_work_plan", dict(items=[dict(title="查询", status="in_progress")],
                                           goal=dict(objective="查询", acceptance=["保存库存"]))
            yield "read_project_file_slice", dict(path="handbook/README.md", line_count=1)
            yield "read_action_handbook", dict(automation_type="browser", actions=["element", "write"])
            pages = json.loads(model.requests[-1]["messages"][-1]["content"])["pages"]
            self.assertEqual([page["action"] for page in pages if page["ok"]], ["element", "write"])
            yield "select_tool_groups", dict(groups=["browser"])
            browser_request = model.requests[-1]
            receipt = browser_request["messages"][-1]
            self.assertEqual(receipt["tool_call_id"], "call_4")
            expected = ["select_tool_groups", "read_action_handbook", "grep_project_text",
                        "read_project_file_slice", "update_work_plan", "inspect_web_page"]
            self.assertEqual(json.loads(receipt["content"])["tools"], expected)
            self.assertEqual([t["function"]["name"] for t in browser_request["tools"]], expected)
            yield "inspect_web_page", dict(url=url, wait_ms=0)
            yield "select_tool_groups", dict(groups=["plan", "execution"])
            yield "create_plan_package", dict(package_path=str(self.t.path.parent), name="report",
                                              automation_type="browser")
            plan = stock_plan(url)
            before = self.t.path.read_bytes()
            yield "write_plan_package_file", dict(target, relative_path="plan.json", json_value={"steps": plan["steps"]})
            rejected = json.loads(model.requests[-1]["messages"][-1]["content"])
            self.assertIs(rejected["executed"], False)
            self.assertIn("缺少顶层 automation_type", rejected["error"])
            self.assertNotIn("步骤数量", rejected["error"])
            self.assertEqual(self.t.path.read_bytes(), before)
            yield "write_plan_package_file", dict(target, relative_path="plan.json", json_value=plan)
            yield "validate_plan", dict(plan_path='{"ref":"abcd1234"}')
            feedback = json.loads(model.requests[-1]["messages"][-1]["content"])
            self.assertFalse(feedback["executed"])
            tool = next(t["function"] for t in model.requests[-1]["tools"] if t["function"]["name"] == "validate_plan")
            token, = tool["parameters"]["properties"]["plan_path"]["anyOf"][1]["properties"]["ref"]["enum"]
            wrong = "12345678" if token != "12345678" else "87654321"
            yield "validate_plan", dict(plan_path={"ref": wrong})
            feedback = json.loads(model.requests[-1]["messages"][-1]["content"])
            self.assertFalse(feedback["executed"])
            self.assertEqual(feedback["error_type"], "invalid_arguments")
            yield "validate_plan", target
            review = "review_plan_quality"
            tool = next(t["function"] for t in model.requests[-1]["tools"] if t["function"]["name"] == review)
            code, = tool["parameters"]["properties"]["plan_path"]["anyOf"][1]["properties"]["ref"]["enum"]
            fields = dict(user_request=request, evidence_summary=f"inspect_web_page {url}")
            yield review, dict(fields, plan_path={"ref": code}, planned_output_path="wrong.txt")
            self.assertIs(json.loads(model.requests[-1]["messages"][-1]["content"])["ok"], False)
            yield review, dict(fields, plan_path=json.dumps({"ref": code}))
            self.assertIs(json.loads(model.requests[-1]["messages"][-1]["content"])["executed"], False)
            yield review, dict(target, **fields)
            yield "run_plan", dict(plan_path=json.dumps({"ref": "abcd1234"}))
            self.assertIs(json.loads(model.requests[-1]["messages"][-1]["content"])["executed"], False)
            yield "run_plan", target
            response = json.loads(model.requests[-1]["messages"][-1]["content"])
            self.assertIs(response["write_receipts"]["items"][0]["matches_previous_text_extract"], True)
            yield "107"

        actions = script()
        model.reply = lambda body: next(actions)
        report = p.run(self.root, self.case, "isolated-test-only", sender=lambda c, r, **kw: model.send(r, **kw))
        self.assertTrue(report["first"] and report["final"], report)
        from blind_metrics import _single_request
        self.assertTrue(_single_request(self.root, self.t.path))
        self.assertEqual(report["executions"], 1)
        self.assertEqual(len(list(self.root.glob("rejected-string-*.json"))), 2)
        evidence, = self.root.glob("rejected-revoked-*.json")
        rejection = p.loop.read(evidence)
        index = rejection["tool_index"]
        self.assertFalse(p.loop.read(self.root / f"tool-{index:02}.json")["result"]["ok"])
        corrected = p.loop.read(self.root / f"tool-{index+1:02}.json")
        self.assertEqual(corrected["name"], "review_plan_quality")
        self.assertEqual(corrected["args"]["plan_path"], str(self.t.path))
        self.assertTrue(corrected["result"]["ok"])
        self.assertFalse(json.loads(rejection["pair"][1]["content"])["executed"])
        self.assertFalse((self.root / f"reference-{rejection['reply']+1:02}.json").exists())
        marker = p.loop.read(self.root / "browser-request.json")
        grep = p.loop.read(self.root / "grep-request.json")
        self.assertEqual(grep["number"], 1)
        self.assertIn(grep["tool"], model.requests[0]["tools"])
        self.assertEqual(grep["tool"]["function"]["name"], "grep_project_text")
        self.assertTrue(p.loop.read(self.root / "reply-01.json")["done"])
        self.assertEqual(marker["number"], 5)
        self.assertIn(marker["instructions"], model.requests[4]["messages"][0]["content"])
        self.assertTrue(p.loop.read(self.root / "reply-05.json")["done"])
        sent, = self.root.glob("sent-run-*.json")
        self.assertEqual(json.loads(p.loop.read(sent)[1]["content"])["write_receipts"]["items"],
                         [dict(type="text", relative_path="text/result.txt", append=False,
                               matches_previous_text_extract=True)])
        self.assertTrue(p.loop.read(self.root / "tool-02.json")["result"]["ok"])
        wrong = dict(report["pages"][0], text="108")
        self.assertFalse(self.case.verify(wrong, "108", "108"))
        self.assertFalse(self.case.verify(report["pages"][0], "107", "108"))


if __name__ == "__main__":
    unittest.main()
