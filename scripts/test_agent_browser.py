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
                "open", "observe", "interact", "batch", "extract", "verify", "save_plan", "close")})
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
