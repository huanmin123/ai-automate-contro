"""Exercise the persistent browser through real MCP stdio, then replay via agent-run."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / "cplan.py")]
HTML = """<meta charset="utf-8">
<input id="person" value="private-initial-value">
<input id="password" type="password"><input id="upload" type="file">
<select id="city"><option value="hz">杭州</option><option value="sh">上海</option></select>
<input id="agree" type="checkbox">
<button id="submit" onclick="
  document.querySelector('#result').textContent = document.querySelector('#agree').checked
    ? document.querySelector('#person').value + '/' + document.querySelector('#city').value
    : '未确认'">提交</button>
<p id="result">待提交</p>
<button id="replace" onclick="
  const old = document.querySelector('#person'); old.replaceWith(old.cloneNode(true))">替换</button>
"""

FORM = """<meta charset="utf-8">
<label for="person">姓名</label><input id="person">
<label for="city">城市</label><select id="city">
  <option value="hz">杭州</option><option value="sh">上海</option>
</select>
<textarea id="note" aria-label="备注"></textarea>
<input aria-label="姓名拼音">
"""

DUPLICATE_RECORD_HTML = """<meta charset="utf-8">
<button onclick="document.querySelector('#log').textContent += 'first;'">提交</button>
<button onclick="document.querySelector('#log').textContent += 'second;'">提交</button>
<p id="log"></p>
"""

SHIFT_RECORD_HTML = """<meta charset="utf-8">
<button id="inject" onclick="
  const hidden = document.createElement('button');
  hidden.style.display = 'none';
  hidden.textContent = '隐藏';
  document.getElementById('box').prepend(hidden);">注入</button>
<div id="box"><button onclick="document.querySelector('#log').textContent = 'clicked'">乙</button></div>
<p id="log"></p>
"""

HIDE_RECORD_HTML = """<meta charset="utf-8">
<button id="hide" onclick="document.querySelector('#target').style.display = 'none'">隐藏</button>
<button id="target" onclick="document.querySelector('#log').textContent = 'clicked'">目标</button>
<p id="log"></p>
"""


class AgentBrowser(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.page = self.root / "form.html"
        self.page.write_text(HTML, encoding="utf-8")
        self.package = self.root / "recorded"
        self.plan = self.package / "plan.json"
        self.env = {"AI_AUTOMATE_PROJECT_ROOT": str(self.root)}

    @asynccontextmanager
    async def server(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = [*CLI[1:], "mcp-browser", "--url", self.page.as_uri(), "--path", str(self.package)]
        params = StdioServerParameters(command=CLI[0], args=args, cwd=self.root, env=self.env)
        async with asyncio.timeout(90), stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            self.session = session
            yield

    async def call(self, tool, key, *, status="passed", **kwargs):
        reply = await self.session.call_tool("browser_" + tool, dict(request_id=key, **kwargs))
        self.assertEqual(reply.isError, status != "passed", reply)
        data = reply.structuredContent
        self.assertEqual(json.loads(reply.content[0].text), data)
        self.assertEqual(data["request_id"], key)
        self.assertEqual(data["status"], status, data)
        if status == "failed":
            self.assertTrue(data["error"])
            record = Path(data["output_dir"]) / f"request-{key}.json"
            self.assertTrue(record.resolve().is_relative_to(self.package / "output"))
            self.assertEqual(json.loads(record.read_text(encoding="utf-8")), data)
        return data

    async def observe(self, key):
        elements = (await self.call("observe", key))["elements"]
        self.assertNotIn("private-initial-value", json.dumps(elements))
        refs = {item["id"]: item["ref"] for item in elements if item.get("id")}
        self.assertNotIn("password", refs)
        self.assertNotIn("upload", refs)
        return refs

    def test_record_and_replay(self):
        asyncio.run(self.record())
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        self.assertEqual(plan["automation_type"], "browser")
        self.assertEqual([step["action"] for step in plan["steps"]],
                         ["open_browser", "navigate", *["element"] * 4, "extract", "assert"])
        proc = subprocess.run(
            [*CLI, "agent-run", "--file", str(self.plan)], cwd=self.root, env={**os.environ, **self.env},
            input=json.dumps(dict(version=1, request_id="replay", variables={})),
            encoding="utf-8", capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertEqual(json.loads(proc.stdout)["status"], "passed")

    async def record(self):
        async with self.server():
            tools = (await self.session.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, {"browser_" + name for name in (
                "open", "observe", "interact", "batch", "fill_form", "extract", "verify", "save_plan", "close")})
            for tool in tools:
                self.assertIn("request_id", tool.inputSchema["required"])
                self.assertFalse(tool.inputSchema["additionalProperties"])
            invalid = await self.session.call_tool("browser_open", dict(request_id="url", url=self.page.as_uri()))
            self.assertTrue(invalid.isError)
            await self.call("open", "open")
            refs = await self.observe("before")
            actions = [
                dict(op="fill", ref=refs["person"], value="  小明"),
                dict(op="select", ref=refs["city"], value="sh"),
                dict(op="check", ref=refs["agree"]),
                dict(op="click", ref=refs["submit"]),
            ]
            invalid = await self.session.call_tool("browser_batch", dict(
                request_id="selector", actions=[dict(actions[0], selector="#person")]))
            self.assertTrue(invalid.isError)
            await self.call("batch", "submit", actions=actions)
            current = await self.observe("after")
            value = await self.call("extract", "read", ref=current["person"], kind="value")
            self.assertEqual(value["value"], "  小明")
            await self.call("verify", "check", ref=current["result"], kind="text", expected="小明/sh")
            saved = await self.call("save_plan", "save")
            self.assertEqual(Path(saved["plan_path"]), self.plan)
            await self.call("close", "close")

    def test_parameterized_recording_and_library_reuse(self):
        asyncio.run(self.parameterized_reuse())

    async def parameterized_reuse(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async with self.server():
            await self.call("open", "open")
            refs = await self.observe("one")
            await self.call("interact", "fill", op="fill", ref=refs["person"], value="  小明", variable="person")
            refs = await self.observe("two")
            await self.call("batch", "submit", actions=[
                dict(op="fill", ref=refs["person"], value="  小明", variable="person"),
                dict(op="select", ref=refs["city"], value="sh", variable="city"),
                dict(op="check", ref=refs["agree"]),
                dict(op="click", ref=refs["submit"]),
            ])
            refs = await self.observe("three")
            await self.call("extract", "read", ref=refs["result"], kind="text")
            await self.call("verify", "city", ref=refs["city"], kind="value", expected="sh",
                            expected_variable="city")
            await self.call("verify", "person", ref=refs["person"], kind="value", expected="  小明",
                            expected_variable="person")
            await self.call("save_plan", "save")
        original = self.plan.read_bytes()
        plan = json.loads(original)
        self.assertEqual(plan["variables"], {"person": "  小明", "city": "sh"})
        self.assertEqual([step["value"] for step in plan["steps"][2:5]],
                         ["{{person}}", "{{person}}", "{{city}}"])
        self.assertEqual([step["expected"] for step in plan["steps"][-2:]], ["{{city}}", "{{person}}"])
        params = StdioServerParameters(command=CLI[0], args=[*CLI[1:], "mcp-library", "--file", str(self.plan)],
                                       cwd=self.root, env=self.env)
        async with asyncio.timeout(60), stdio_client(params) as streams, ClientSession(*streams) as library:
            await library.initialize()
            match = await library.call_tool("plan_match", dict(request_id="match", query="recorded person=小红 city=hz"))
            data = match.structuredContent
            args = dict(plan_id=data["selected_id"], variables=data["matches"][0]["variables"])
            self.assertEqual(args["variables"], {"person": "小红", "city": "hz"})
            check = await library.call_tool("plan_preflight", dict(request_id="check", **args))
            self.assertFalse(check.isError, check)
            self.assertEqual(check.structuredContent["variable_types"], {"person": "string", "city": "string"})
            self.assertFalse((self.package / "output/agent-check").exists())
            result = await library.call_tool("plan_run", dict(request_id="reuse", **args))
            self.assertFalse(result.isError, result)
            events = Path(result.structuredContent["output_dir"]) / "events.jsonl"
            rows = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["fields"]["value"] for e in rows if e["message"] == "value extracted"], ["小红/hz"])
        self.assertEqual(original, self.plan.read_bytes())

    def test_fill_form_replay(self):
        self.page.write_text(FORM, encoding="utf-8")
        asyncio.run(self.record_form())
        plan = json.loads(self.plan.read_bytes())
        self.assertEqual(plan["variables"], {"person": "  小明", "city": "sh"})
        steps = plan["steps"][2:8]
        self.assertEqual([(step["action"], step["type"]) for step in steps],
                         [("element", "fill"), ("element", "select"), ("element", "fill"),
                          *[("assert", "value")] * 3])
        self.assertEqual([step["label"] for step in steps], ["姓名", "城市", "备注"] * 2)
        for step in steps:
            self.assertIs(step["exact"], True)
            self.assertNotIn("selector", step)
        values = ["{{person}}", "{{city}}", "  留言 "]
        self.assertEqual([step["value"] for step in steps[:3]], values)
        self.assertEqual([step["expected"] for step in steps[3:]], values)
        proc = subprocess.run(
            [*CLI, "agent-run", "--file", str(self.plan)], cwd=self.root, env={**os.environ, **self.env},
            input=json.dumps(dict(version=1, request_id="replay", variables={"person": "小红", "city": "hz"})),
            encoding="utf-8", capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "passed")
        events = Path(result["output_dir"]) / "events.jsonl"
        rows = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["fields"]["value"] for e in rows if e["message"] == "value extracted"],
                         ["小红", "hz"])

    async def record_form(self):
        async with self.server():
            await self.call("open", "open")
            await self.observe("before")
            fields = [dict(label="姓名", value="  小明", variable="person"),
                      dict(label="城市", value="sh", variable="city"), dict(label="备注", value="  留言 ")]
            invalid = await self.session.call_tool("browser_fill_form", dict(
                request_id="selector", fields=[dict(fields[0], selector="#person")]))
            self.assertTrue(invalid.isError)
            result = await self.call("fill_form", "form", fields=fields)
            self.assertEqual(result["completed"], 3)
            refs = await self.observe("after")
            for name in ("person", "city"):
                await self.call("extract", name, ref=refs[name], kind="value")
            await self.call("verify", "verify", ref=refs["city"], kind="value", expected="sh",
                            expected_variable="city")
            await self.call("save_plan", "save")

    def test_fill_form_rejections(self):
        for case, markup, completed in (
            ("ambiguous", '<input aria-label="城市">', 0),
            ("alias", '<label for="person">别名</label>', 0),
            ("unobserved", "", 0),
            ("conflict", "", 0),
            ("disabled", '<script>city.options[1].disabled = true</script>', 0),
            ("collision", '<script>city.options[0].label = "sh"</script>', 0),
            ("multiple", '<script>city.multiple = true</script>', 0),
            ("number", '<script>person.type = "number"</script>', 0),
            ("replaced", '<script>person.oninput = () => city.replaceWith(city.cloneNode(true))</script>', 1),
            ("changed", '<script>city.onchange = () => { city.value = "hz" }</script>', 2),
            ("earlier", '<script>city.onchange = () => { person.value = "Bob" }</script>', 2),
        ):
            with self.subTest(case=case):
                self.page.write_text(FORM + markup, encoding="utf-8")
                self.package = self.root / case
                self.plan = self.package / "plan.json"
                asyncio.run(self.reject_form(case, completed))

    async def reject_form(self, case, completed):
        async with self.server():
            await self.call("open", "open")
            await self.observe("all")
            if case == "unobserved":
                await self.call("observe", "partial", limit=1)
            fields = [dict(label="姓名", value="123", variable="person"),
                      dict(label="别名" if case == "alias" else "城市", value="sh")]
            if case == "conflict":
                fields[1]["variable"] = "person"
            failed = await self.call("fill_form", "form", status="failed", fields=fields)
            self.assertEqual(failed["completed"], completed, failed)
            await self.call("observe", "closed", status="failed")
            await self.cannot_save()

    def test_fill_form_requires_explicit_verification(self):
        self.page.write_text(FORM, encoding="utf-8")
        asyncio.run(self.unverified_form())

    async def unverified_form(self):
        async with self.server():
            await self.call("open", "open")
            refs = await self.observe("before")
            await self.call("verify", "initial", ref=refs["city"], kind="value", expected="hz")
            await self.call("fill_form", "form", fields=[dict(label="城市", value="sh")])
            await self.cannot_save()

    def test_invalid_recording_bindings(self):
        for case in ("batch", "prior", "builtin", "last", "extracted_4", "bad.name", "click",
                     "unknown_assertion", "mismatched_assertion"):
            with self.subTest(case=case):
                self.package = self.root / case
                self.plan = self.package / "plan.json"
                asyncio.run(self.invalid_binding(case))

    async def invalid_binding(self, case):
        async with self.server():
            await self.call("open", "open")
            refs = await self.observe("one")
            if case in ("prior", "unknown_assertion", "mismatched_assertion"):
                await self.call("interact", "person", op="fill", ref=refs["person"], variable="person", value="Amy")
                refs = await self.observe("two")
            if case.endswith("_assertion"):
                failed = await self.call("verify", "invalid", status="failed", kind="value", ref=refs["person"],
                                         expected="Amy" if case == "unknown_assertion" else "Amy ",
                                         expected_variable="unknown" if case == "unknown_assertion" else "person")
            else:
                key = {"prior": "person", "batch": "person", "builtin": "config"}.get(case, case)
                actions = [dict(op="fill", ref=refs["person"], value="Amy", variable="person")
                           if case == "batch" else dict(op="click", ref=refs["submit"])]
                actions.append(dict(op="click", ref=refs["submit"], variable=key) if case == "click" else
                               dict(op="fill", ref=refs["person"], value="Bob", variable=key))
                failed = await self.call("batch", "invalid", status="failed", actions=actions)
            self.assertEqual(failed["completed"], 0)
            await self.cannot_save()

    async def cannot_save(self):
        await self.call("save_plan", "save", status="failed")
        self.assertFalse(self.plan.exists())

    def test_replaced_node_stops_second_action(self):
        asyncio.run(self.replaced_node())

    async def replaced_node(self):
        async with self.server():
            await self.call("open", "open")
            refs = await self.observe("seen")
            failed = await self.call("batch", "replace", status="failed", actions=[
                dict(op="click", ref=refs["replace"]),
                dict(op="fill", ref=refs["person"], value="changed"),
            ])
            self.assertEqual(failed["completed"], 1)
            await self.call("observe", "closed", status="failed")
            await self.cannot_save()

    def test_same_name_buttons_click_observed_target(self):
        self.page.write_text(DUPLICATE_RECORD_HTML, encoding="utf-8")
        asyncio.run(self.same_name_buttons())

    async def same_name_buttons(self):
        async with self.server():
            await self.call("open", "open")
            elements = (await self.call("observe", "seen"))["elements"]
            buttons = [item for item in elements if item["tag"] == "button" and item.get("text") == "提交"]
            self.assertEqual(len(buttons), 2, elements)
            self.assertNotEqual(buttons[0]["ref"], buttons[1]["ref"])
            await self.call("interact", "click", op="click", ref=buttons[1]["ref"])
            refs = await self.observe("after")
            value = await self.call("extract", "log", ref=refs["log"], kind="text")
            self.assertEqual(value["value"], "second;")

    def test_hidden_sibling_shift_invalidates_observed_target(self):
        self.page.write_text(SHIFT_RECORD_HTML, encoding="utf-8")
        asyncio.run(self.hidden_sibling_shift())

    async def hidden_sibling_shift(self):
        async with self.server():
            await self.call("open", "open")
            elements = (await self.call("observe", "seen"))["elements"]
            inject = next(item for item in elements if item.get("id") == "inject")
            target = next(item for item in elements if item["tag"] == "button" and item.get("text") == "乙")
            failed = await self.call("batch", "shift", status="failed", actions=[
                dict(op="click", ref=inject["ref"]),
                dict(op="click", ref=target["ref"]),
            ])
            self.assertEqual(failed["completed"], 1)
            self.assertIn("目标不唯一、不可见或已变化", failed["error"])
            await self.cannot_save()

    def test_hidden_target_rejected_after_observe(self):
        self.page.write_text(HIDE_RECORD_HTML, encoding="utf-8")
        asyncio.run(self.hidden_target())

    async def hidden_target(self):
        async with self.server():
            await self.call("open", "open")
            elements = (await self.call("observe", "seen"))["elements"]
            hide = next(item for item in elements if item.get("id") == "hide")
            target = next(item for item in elements if item.get("id") == "target")
            failed = await self.call("batch", "hide", status="failed", actions=[
                dict(op="click", ref=hide["ref"]),
                dict(op="click", ref=target["ref"]),
            ])
            self.assertEqual(failed["completed"], 1)
            self.assertIn("目标不唯一、不可见或已变化", failed["error"])
            await self.cannot_save()

    def test_interaction_revokes_verification(self):
        asyncio.run(self.revoked())

    async def revoked(self):
        async with self.server():
            await self.call("open", "open")
            refs = await self.observe("seen")
            await self.call("verify", "check", ref=refs["result"], kind="text", expected="待提交")
            await self.call("interact", "submit", op="click", ref=refs["submit"])
            await self.cannot_save()

    def test_idle_navigation_before_observation(self):
        asyncio.run(self.idle_navigation("observe"))

    def test_idle_navigation_before_save(self):
        asyncio.run(self.idle_navigation("save_plan"))

    async def idle_navigation(self, tool):
        (self.root / "outside.html").write_text("<h1>outside-private-marker</h1>", encoding="utf-8")
        self.page.write_text(
            '<h1 id="title">Inside</h1><script>setTimeout(() => location.href="outside.html", 1200)</script>',
            encoding="utf-8",
        )
        async with self.server():
            await self.call("open", "start")
            if tool == "save_plan":
                refs = await self.observe("inside")
                await self.call("verify", "verified", ref=refs["title"], kind="text", expected="Inside")
            await asyncio.sleep(1.8)
            result = await self.call(tool, "after", status="failed")
            self.assertIn("授权范围", result["error"])
            self.assertNotIn("outside-private-marker", json.dumps(result))
            self.assertNotIn("elements", result)
            await self.cannot_save()

    def test_file_navigation_stops_recording(self):
        other = self.root / "other.html"
        other.write_text("<p>Another document</p>", encoding="utf-8")
        self.page.write_text('<a id="leave" href="other.html">Leave</a>', encoding="utf-8")
        asyncio.run(self.leave())

    async def leave(self):
        async with self.server():
            await self.call("open", "start")
            refs = await self.observe("initial")
            result = await self.call("interact", "leave", status="failed", ref=refs["leave"], op="click")
            self.assertIn("授权范围", result["error"])
            await self.cannot_save()

    def test_compact_observation(self):
        self.page.write_text('<div id="container"><textarea>private-initial-value</textarea></div>'
                             '<p id="line">Short text</p>', encoding="utf-8")
        asyncio.run(self.paginate())

    async def paginate(self):
        async with self.server():
            await self.call("open", "start")
            first = await self.call("observe", "first", offset=0, limit=1)
            self.assertTrue(first["has_more"])
            self.assertNotIn("private-initial-value", json.dumps(first))
            second = await self.call("observe", "second", offset=1, limit=2)
            self.assertFalse(second["has_more"])
            self.assertNotIn("private-initial-value", json.dumps(second))
            await self.call("extract", "stale", status="failed", ref=first["elements"][0]["ref"], kind="text")

    def test_template_preflight_before_first_action(self):
        asyncio.run(self.template())

    async def template(self):
        async with self.server():
            await self.call("open", "open")
            refs = await self.observe("seen")
            failed = await self.call("batch", "template", status="failed", actions=[
                dict(op="click", ref=refs["submit"]),
                dict(op="fill", ref=refs["person"], value="{{last}}"),
            ])
            self.assertEqual(failed["completed"], 0)
            self.assertIn("模板", failed["error"])
            await self.cannot_save()


if __name__ == "__main__":
    unittest.main()
