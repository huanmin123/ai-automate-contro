"""Exercise the fixed plan library over MCP stdio in a temporary project."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]


class AgentLibrary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.first = self.fixture("z", "Review", manual=True)
        self.second = self.fixture("a", "Ready")
        self.hidden = self.fixture("hidden", "Ready")

    def fixture(self, folder, tag, manual=False):
        path = self.root / "plans" / folder / "plan.json"
        path.parent.mkdir(parents=True)
        steps = [dict(action="write", type="json", path="label.json", value="{{label}}")]
        if manual:
            steps.append(dict(action="manual_confirm", prompt="stop"))
        plan = dict(name="同名", tags=[tag], automation_type="browser", variables={"label": "private"}, steps=steps)
        path.write_text(json.dumps(plan), encoding="utf-8")
        return path

    @asynccontextmanager
    async def session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = [str(ROOT / "cplan.py"), "mcp-library"]
        for path in (self.first, self.first.parent / ".." / "z" / "plan.json", self.second):
            args.extend(["--file", str(path)])
        server = StdioServerParameters(command=sys.executable, args=args, cwd=self.root,
                                       env={"AI_AUTOMATE_PROJECT_ROOT": str(self.root)})
        async with asyncio.timeout(60), stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session

    async def test_search_and_reject_unbound(self):
        async with self.session() as session:
            tools = (await session.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, {
                "plan_search", "plan_match", "plan_preflight", "plan_run", "plan_diagnose", "plan_repair",
                "plan_batch_status", "plan_batch_next",
            })
            for tool in tools:
                self.assertFalse(tool.inputSchema["additionalProperties"])
                self.assertCountEqual(tool.inputSchema["properties"], tool.inputSchema["required"])
            result = await session.call_tool("plan_search", dict(request_id="search", query="同名"))
            self.assertFalse(result.isError, result)
            self.assertEqual(result.structuredContent["plans"], [
                dict(plan_id=key, name="同名", tags=[tag], automation_type="browser", variables=["label"])
                for key, tag in (("p1", "Review"), ("p2", "Ready"))
            ])
            args = dict(request_id="unknown", plan_id=str(self.hidden), variables={})
            rejected = await session.call_tool("plan_run", args)
            self.assertTrue(rejected.isError)
            self.assertEqual(rejected.structuredContent["status"], "rejected")
            extra = await session.call_tool("plan_run", dict(args, plan_id="p2", file=str(self.hidden)))
            self.assertTrue(extra.isError)
            self.assertFalse(list(self.root.rglob("output")))

    async def test_read_only_preflight_and_fresh_run_checks(self):
        plan = json.loads(self.second.read_text(encoding="utf-8"))
        plan["variables"].update(count=1, flag=True, items=[1], last="reserved", plan_dir="reserved",
                                 default="{{label}}")
        self.second.write_text(json.dumps(plan), encoding="utf-8")
        async with self.session() as session:
            args = dict(request_id="check", plan_id="p2", variables={"label": "ok"})
            result = await session.call_tool("plan_preflight", args)
            self.assertFalse(result.isError, result)
            self.assertEqual(result.structuredContent, dict(
                request_id="check", status="passed",
                variable_types=dict(label="string", count="number", flag="boolean", default="string"),
            ))
            for change, reason in (
                (dict(plan_id="p1"), "manual_confirm"),
                (dict(plan_id="p3"), "未知 plan_id"),
                (dict(variables={"items": 1}), "有限数值"),
                (dict(variables={"plan_dir": "x"}), "内置变量"),
                (dict(variables={"last": "x"}), "内置变量"),
                (dict(variables={"count": True}), "类型不匹配"),
                (dict(variables={"label": "text {{"}), "模板"),
            ):
                reply = await session.call_tool("plan_preflight", {**args, **change})
                self.assertTrue(reply.isError, reply)
                self.assertEqual(reply.structuredContent["status"], "rejected")
                self.assertIn(reason, reply.structuredContent["error"])
            self.assertFalse(list(self.root.rglob("output")))
            plan["steps"].append(dict(action="manual_confirm", prompt="stop"))
            self.second.write_text(json.dumps(plan), encoding="utf-8")
            reply = await session.call_tool("plan_run", args)
            self.assertEqual(reply.structuredContent["status"], "rejected")
            self.assertIn("manual_confirm", reply.structuredContent["error"])
            self.assertFalse(list(self.root.rglob("output")))

    async def test_explicit_reuse_and_preflight(self):
        async with self.session() as session:
            result = await session.call_tool("plan_search", dict(request_id="tag", query="ready"))
            selected, = result.structuredContent["plans"]
            self.assertEqual(selected["plan_id"], "p2")
            self.assertFalse(list(self.root.rglob("output")))
            tied = await session.call_tool("plan_match", dict(request_id="tie", query="同名"))
            self.assertIsNone(tied.structuredContent["selected_id"])
            for key in ("run1", "run2"):
                match = await session.call_tool("plan_match", dict(request_id="match-" + key, query=f"Ready label={key}"))
                self.assertFalse(match.isError, match)
                suggestion = match.structuredContent
                self.assertEqual(suggestion["selected_id"], "p2")
                self.assertFalse((self.second.parent / "output" / f"agent-{key}").exists())
                args = dict(request_id=key, plan_id=suggestion["selected_id"],
                            variables=suggestion["matches"][0]["variables"])
                checked = await session.call_tool("plan_preflight", args)
                self.assertFalse(checked.isError, checked)
                reply = await session.call_tool("plan_run", args)
                self.assertFalse(reply.isError, reply)
                output = self.second.parent / "output"
                self.assertEqual(Path(reply.structuredContent["output_dir"]), output / f"agent-{key}")
                self.assertEqual(json.loads((output / "json/label.json").read_text(encoding="utf-8")), key)
            duplicate = await session.call_tool("plan_run", args)
            self.assertEqual(duplicate.structuredContent["status"], "rejected")
            manual = await session.call_tool("plan_run", dict(args, request_id="blocked", plan_id="p1"))
            self.assertTrue(manual.isError)
            self.assertIn("manual_confirm", manual.structuredContent["error"])
            self.assertFalse((self.first.parent / "output/json/label.json").exists())
            self.assertFalse((self.hidden.parent / "output").exists())


if __name__ == "__main__":
    unittest.main()
