"""Exercise table discovery, reuse and repair through real MCP stdio and Chromium."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
OBSERVE = "observe_tables"
BUILD = "build_table_plan"
RUN = "run_table_plan"
REPAIR = "repair_table_plan"


def table(identifier="orders", rows=(("A", "10"), ("B", "20"))):
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return (f'<table id="{identifier}"><thead><tr><th>订单</th><th>金额</th></tr></thead>'
            f"<tbody>{body}</tbody></table>")


class AgentExplore(unittest.TestCase):
    @asynccontextmanager
    async def server(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.page = root / "orders.html"
            self.workspace = root / "explore"
            self.publish(table())
            args = [str(ROOT / "cplan.py"), "mcp-explore", "--url", self.page.as_uri(),
                    "--path", str(self.workspace)]
            params = StdioServerParameters(command=sys.executable, args=args, cwd=root,
                                           env={"AI_AUTOMATE_PROJECT_ROOT": str(root)})
            async with asyncio.timeout(120), stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                self.session = session
                yield

    def publish(self, html):
        self.page.write_text('<meta charset="utf-8">' + html, encoding="utf-8")

    async def call(self, tool, request_id, *, error=False, **kwargs):
        reply = await self.session.call_tool(tool, dict(request_id=request_id, **kwargs))
        self.assertEqual(reply.isError, error, reply)
        data = reply.structuredContent
        if not error:
            self.assertEqual(json.loads(reply.content[0].text), data)
            self.assertEqual(data["request_id"], request_id)
            self.assertEqual(data["status"], "passed")
        return data

    async def export(self, tool, request_id, rows, **kwargs):
        data = await self.call(tool, request_id, **kwargs)
        plan = Path(data["plan_path"])
        artifact = Path(data["artifact"])
        for path in (plan, artifact):
            self.assertTrue(path.is_absolute() and path.resolve().is_relative_to(self.workspace), path)
        self.assertEqual(plan.name, "plan.json")
        self.assertEqual(json.loads(plan.read_text(encoding="utf-8"))["automation_type"], "browser")
        self.assertEqual(data["row_count"], len(rows))
        self.assertEqual(json.loads(artifact.read_text(encoding="utf-8")),
                         [{"订单": order, "金额": amount} for order, amount in rows])
        return plan, artifact

    async def build(self):
        observation = await self.call(OBSERVE, "initial")
        self.assertEqual(observation["tables"], [dict(index=0, headers=["订单", "金额"], row_count=2)])
        return await self.export(BUILD, "build", [("A", "10"), ("B", "20")], observation_id="initial", index=0)

    def test_cancelled_build_cannot_publish(self):
        asyncio.run(self.cancelled_build())

    async def cancelled_build(self):
        from mcp import StdioServerParameters, types
        from mcp.client.stdio import stdio_client
        from mcp.shared.message import SessionMessage

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.page = root / "orders.html"
            self.publish(table())
            workspace = root / "new"
            args = [str(ROOT / "cplan.py"), "mcp-explore", "--url", self.page.as_uri(), "--path", str(workspace)]
            params = StdioServerParameters(command=sys.executable, args=args, cwd=root,
                                           env={"AI_AUTOMATE_PROJECT_ROOT": str(root)})
            async with asyncio.timeout(45), stdio_client(params) as (reader, writer):
                async def send(method, params, **extra):
                    data = dict(jsonrpc="2.0", method=method, params=params, **extra)
                    await writer.send(SessionMessage(types.JSONRPCMessage.model_validate(data)))

                async def response(number):
                    while True:
                        reply = (await reader.receive()).message.root
                        if getattr(reply, "id", None) == number:
                            return reply.result

                await send("initialize", dict(protocolVersion=types.LATEST_PROTOCOL_VERSION,
                           capabilities={}, clientInfo=dict(name="explore-test", version="1")), id=1)
                await response(1)
                await send("notifications/initialized", {})
                await send("tools/call", dict(name=OBSERVE, arguments=dict(request_id="seen")), id=2)
                self.assertFalse((await response(2))["isError"])
                await send("tools/call", dict(name=BUILD, arguments=dict(
                    request_id="draft", observation_id="seen", index=0)), id=3)
                output = workspace / "job-draft/export/output"
                while not (output / "run/state.json").exists():
                    await asyncio.sleep(0.02)
                await send("notifications/cancelled", dict(requestId=3, reason="cancel build"))
                await send("tools/call", dict(name=RUN, arguments=dict(request_id="after")), id=4)
                followup = (await response(4))["structuredContent"]
                self.assertIn("没有已验证", followup["error"])
                self.assertTrue((output / "run/result.json").exists())
                self.assertFalse((output / "exploration.json").exists())
                self.assertFalse((workspace / "job-after/export").exists())

    def test_observation_error_and_uncertain_run(self):
        from ai_automate_contro.app import agent_explore
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.page = root / "orders.html"
            self.publish(table())
            session = agent_explore.Session(root, self.page.as_uri(), root)
            with patch.object(agent_explore, "scan_tables", side_effect=RuntimeError("capture failed")):
                reply = session.invoke(OBSERVE, dict(request_id="capture"))
                self.assertEqual(reply["status"], "failed")
                self.assertEqual(reply["error"], "capture failed")
                self.assertTrue((root / "job-capture/observe/output/run/result.json").is_file())
            with patch.object(agent_explore, "execute_plan", side_effect=RuntimeError("interrupted")) as run:
                reply = session.invoke(OBSERVE, dict(request_id="lost"))
                self.assertEqual(reply["status"], "unknown")
                run.assert_called_once()
            self.assertFalse(session.candidates)
            self.assertIsNone(session.active)

    def test_new_id_keeps_valid_locator(self):
        asyncio.run(self.new_id_keeps_valid_locator())

    async def new_id_keeps_valid_locator(self):
        async with self.server():
            self.publish(table().replace(' id="orders"', ''))
            original, _ = await self.build()
            self.assertIn(":nth-match(table, 1)", original.read_text(encoding="utf-8"))
            self.publish(table("new_id", [("C", "30")]))
            reused, _ = await self.export(RUN, "new-id", [("C", "30")])
            self.assertEqual(original.read_bytes(), reused.read_bytes())
            await self.call(REPAIR, "no-repair", error=True)

    def test_reuse_and_repair(self):
        asyncio.run(self.reuse_and_repair())

    async def reuse_and_repair(self):
        async with self.server():
            original, artifact = await self.build()
            snapshot = original.read_bytes(), artifact.read_bytes()
            rows = [("C", "30")]
            self.publish(table(rows=rows))
            reused, current = await self.export(RUN, "reuse", rows)
            self.assertNotEqual(original, reused)
            self.assertNotEqual(artifact, current)
            self.assertEqual((original.read_bytes(), artifact.read_bytes()), snapshot)
            await self.call(REPAIR, "premature", error=True)
            self.publish(table("renamed", rows))
            await self.call(RUN, "missing", error=True)
            repaired, _ = await self.export(REPAIR, "repair", rows)
            self.assertNotEqual(repaired, reused)
            await self.call(REPAIR, "repeat", error=True)
            await self.export(RUN, "verified", rows)

    def test_ambiguous_repair_preserves_version(self):
        asyncio.run(self.ambiguous_repair())

    async def ambiguous_repair(self):
        async with self.server():
            await self.build()
            self.publish(table("left") + table("right"))
            await self.call(RUN, "missing", error=True)
            await self.call(REPAIR, "ambiguous", error=True)
            self.publish(table("left"))
            await self.call(REPAIR, "repeat", error=True)
            self.publish(table())
            await self.export(RUN, "original", [("A", "10"), ("B", "20")])

    def test_invalid_rows(self):
        asyncio.run(self.invalid_rows())

    async def invalid_rows(self):
        async with self.server():
            await self.build()
            for name, rows in (("short", [["A"]]), ("wide", [["B", "20", "extra"]]), ("empty", [])):
                self.publish(table(rows=rows))
                await self.call(RUN, name, error=True)
                await self.call(REPAIR, f"repair-{name}", error=True)
                self.assertEqual((await self.call(OBSERVE, f"observe-{name}"))["tables"], [])

    def test_schema_and_candidate_lifetime(self):
        asyncio.run(self.schema_and_candidate_lifetime())

    async def schema_and_candidate_lifetime(self):
        async with self.server():
            tools = (await self.session.list_tools()).tools
            self.assertCountEqual([tool.name for tool in tools], [OBSERVE, BUILD, RUN, REPAIR])
            for tool in tools:
                fields = {"request_id", "observation_id", "index"} if tool.name == BUILD else {"request_id"}
                self.assertEqual(set(tool.inputSchema["properties"]), fields)
                self.assertEqual(set(tool.inputSchema["required"]), fields)
                self.assertFalse(tool.inputSchema["additionalProperties"])
            await self.call(OBSERVE, "extra", url=self.page.as_uri(), error=True)
            await self.call(OBSERVE, "old")
            await self.call(OBSERVE, "latest")
            await self.call(BUILD, "stale", observation_id="old", index=0, error=True)
            await self.call(OBSERVE, "before-change")
            self.publish(table(rows=[["A"]]))
            await self.call(BUILD, "invalid", observation_id="before-change", index=0, error=True)
            self.publish(table())
            await self.call(BUILD, "retry", observation_id="before-change", index=0, error=True)
            await self.call(RUN, "unverified", error=True)
            await self.build()
            await self.call(BUILD, "consumed", observation_id="initial", index=0, error=True)
            await self.call(RUN, "build", error=True)


if __name__ == "__main__":
    unittest.main()
