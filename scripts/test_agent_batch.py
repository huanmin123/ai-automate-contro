"""Check durable batch progress across independent local MCP stdio services."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]


class AgentBatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.entry = self.root / "plans/demo/plan.json"
        self.entry.parent.mkdir(parents=True)
        self.output = self.entry.parent / "output"
        self.items = [dict(item_id=key, variables={"label": key}) for key in ("one", "two")]
        self.plan = dict(name="demo", automation_type="browser", variables={"label": "initial"},
                         steps=[dict(action="write", type="json", path="label.json", value="{{label}}")])
        self.entry.write_text(json.dumps(self.plan), encoding="utf-8")

    @asynccontextmanager
    async def session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = [str(ROOT / "cplan.py"), "mcp-library", "--file", str(self.entry)]
        server = StdioServerParameters(command=sys.executable, args=args, cwd=self.root,
                                       env={"AI_AUTOMATE_PROJECT_ROOT": str(self.root)})
        async with asyncio.timeout(60), stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            search = await session.call_tool("plan_search", dict(request_id="find", query="demo"))
            plan, = search.structuredContent["plans"]
            yield session, plan["plan_id"]

    async def call(self, service, key, index=None, *, batch="jobs", items=None, blocked=False):
        session, plan_id = service
        args = dict(request_id=key, plan_id=plan_id, batch_id=batch)
        tool = "plan_batch_status"
        if index is not None:
            tool = "plan_batch_next"
            args.update(index=index, items=self.items if items is None else items)
        reply = await session.call_tool(tool, args)
        data = reply.structuredContent
        self.assertIsNotNone(data, reply)
        self.assertEqual(data["request_id"], key)
        self.assertEqual(reply.isError, data["status"] != "passed", data)
        if blocked is not None:
            self.assertEqual(reply.isError, blocked, data)
        if reply.isError:
            self.assertTrue(data["error"], data)
            self.assertIsNone(data["next_index"], data)
        return data

    def progress(self, data, completed):
        self.assertEqual(data["completed"], completed, data)
        self.assertEqual(data["next_index"], completed if completed < len(self.items) else None, data)

    async def test_preflight_all_before_reservation(self):
        async with self.session() as service:
            missing = await self.call(service, "missing", blocked=True)
            self.assertEqual(missing["status"], "rejected")
            invalid = [self.items[0], dict(self.items[1], variables={"label": False})]
            await self.call(service, "bad", 0, items=invalid, blocked=True)
            await self.call(service, "duplicate", 0, items=[self.items[0]] * 2, blocked=True)
            await self.call(service, "skip", 1, blocked=True)
            self.assertFalse(self.output.exists())

    async def test_restart_and_replay(self):
        async with self.session() as service:
            first = await self.call(service, "first", 0)
            self.progress(first, 1)
            self.assertNotEqual(first["run_request_id"], "first")
            self.assertEqual(json.loads((self.output / "json/label.json").read_bytes()), "one")
        async with self.session() as service:
            self.progress(await self.call(service, "resume"), 1)
            await self.call(service, "again", 0, blocked=True)
            await self.call(service, "other", 0, batch="different", blocked=True)
            self.assertEqual(list(self.output.glob("agent-*")), [self.output / ("agent-" + first["run_request_id"])])
            last = await self.call(service, "last", 1)
            self.progress(last, 2)
            self.assertNotEqual(last["run_request_id"], first["run_request_id"])
            self.progress(await self.call(service, "finished"), 2)
            await self.call(service, "repeat", 1, blocked=True)
            self.assertEqual(json.loads((self.output / "json/label.json").read_bytes()), "two")
            self.assertEqual(len(list(self.output.glob("agent-*"))), 2)

    async def test_input_and_package_binding(self):
        async with self.session() as service:
            await self.call(service, "first", 0)
            changed = [self.items[0], dict(self.items[1], variables={"label": "changed"})]
            await self.call(service, "changed", 1, items=changed, blocked=True)
            await self.call(service, "order", 1, items=self.items[::-1], blocked=True)
            config = self.root / "plans/config.json"
            config.write_text('{"post_run_inspection":{"enabled":false}}', encoding="utf-8")
            await self.call(service, "config", 1, blocked=True)
            config.unlink()
            self.progress(await self.call(service, "restored"), 1)
            self.entry.with_name("resource.txt").write_text("changed", encoding="utf-8")
            await self.call(service, "package", 1, blocked=True)
            self.assertEqual(len(list(self.output.glob("agent-*"))), 1)

    async def test_inconsistent_evidence_and_lost_receipt(self):
        async with self.session() as service:
            first = await self.call(service, "first", 0)
            run = self.output / ("agent-" + first["run_request_id"])
            for name in ("state", "result"):
                report = run / (name + ".json")
                original = report.read_bytes()
                report.write_text(json.dumps(dict(json.loads(original), status="failed")), encoding="utf-8")
                await self.call(service, name, blocked=True)
                await self.call(service, name + "-next", 1, blocked=True)
                report.write_bytes(original)
                self.progress(await self.call(service, name + "-restored"), 1)
            marker, = self.output.glob("batches/*/done-0.json")
            for path, field in ((marker.with_name("manifest.json"), "manifest"), (marker, "receipt")):
                original = path.read_bytes()
                record = json.loads(original)
                if field == "manifest":
                    record[field]["ids"] = []
                else:
                    record[field]["status"] = "failed"
                path.write_text(json.dumps(record), encoding="utf-8")
                await self.call(service, field, blocked=True)
                await self.call(service, field + "-next", 1, blocked=True)
                path.write_bytes(original)
            marker.unlink()
        async with self.session() as service:
            lost = await self.call(service, "unknown", blocked=True)
            self.assertEqual(lost["status"], "unknown")
            self.assertEqual(lost["run_request_id"], first["run_request_id"])
            await self.call(service, "retry", 0, blocked=True)
            await self.call(service, "advance", 1, blocked=True)
            await self.call(service, "replace", 0, batch="other", blocked=True)
            self.assertEqual(list(self.output.glob("agent-*")), [run])

    async def test_failed_run_is_not_diagnosis_binding(self):
        self.plan["steps"] = [dict(action="variable", type="copy", source="missing", target="value")]
        self.entry.write_text(json.dumps(self.plan), encoding="utf-8")
        async with self.session() as service:
            failed = await self.call(service, "failure", 0, blocked=True)
            self.assertEqual(failed["status"], "failed")
            session, plan_id = service
            diagnosis = await session.call_tool("plan_diagnose", dict(
                request_id="inspect", plan_id=plan_id, run_request_id=failed["run_request_id"],
            ))
            self.assertEqual(diagnosis.structuredContent["status"], "rejected")
            status = await self.call(service, "status", blocked=True)
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["completed"], 0)
            await self.call(service, "retry", 0, blocked=True)
            await self.call(service, "advance", 1, blocked=True)
            self.assertEqual(len(list(self.output.glob("agent-*"))), 1)

    async def test_independent_services_compete_for_same_item(self):
        async with self.session() as left, self.session() as right:
            replies = await asyncio.gather(
                self.call(left, "left", 0, batch="a", blocked=None),
                self.call(right, "right", 0, batch="b", blocked=None),
            )
            winner, = [reply for reply in replies if reply["status"] == "passed"]
            self.progress(winner, 1)
            self.assertEqual(list(self.output.glob("agent-*")), [self.output / ("agent-" + winner["run_request_id"])])


if __name__ == "__main__":
    unittest.main()
