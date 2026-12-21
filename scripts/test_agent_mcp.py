"""Compare real CLI, SDK and MCP stdio runs without opening a browser."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from ai_automate_contro.agent import run_plan


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class AgentMcp(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, AI_AUTOMATE_PROJECT_ROOT=str(self.root)))
        self.write = dict(action="write", type="json", path="label.json", value="{{label}}")
        self.args = dict(request_id="demo", variables={"label": "本次写入"})

    def fixture(self, name, steps):
        entry = self.root / "plans" / name / "plan.json"
        entry.parent.mkdir(parents=True)
        plan = dict(name="demo", automation_type="browser", variables={"label": "initial"}, steps=steps)
        entry.write_text(json.dumps(plan), encoding="utf-8")
        return entry

    def cli(self, entry, status):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "cplan.py"), "agent-run", "--file", str(entry)],
            input=json.dumps(dict(version=1, **self.args)), encoding="utf-8", capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode, {"passed": 0, "failed": 1, "rejected": 2}[status], proc.stderr)
        return json.loads(proc.stdout)

    async def mcp(self, entry, status, *, check_root=False):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = [str(ROOT / "cplan.py"), "mcp", "--file", str(entry)]
        env = {"AI_AUTOMATE_PROJECT_ROOT": str(self.root)}
        if check_root:
            # Supply the resolved root independently of both cwd and the environment.
            args = ["-c", "import sys; from pathlib import Path; "
                    "from ai_automate_contro.app.cli import run_cplan_cli; "
                    "sys.exit(run_cplan_cli(Path(sys.argv[1]), sys.argv[2:]))", str(self.root), *args[1:]]
            env = {"PYTHONPATH": str(ROOT / "src"), "AI_AUTOMATE_PROJECT_ROOT": ""}
        server = StdioServerParameters(command=sys.executable, args=args, cwd=entry.parent, env=env)
        async with asyncio.timeout(60), stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            self.assertEqual([tool.name for tool in tools], ["agent_run"])
            schema = tools[0].inputSchema
            self.assertEqual(set(schema["properties"]), set(self.args))
            self.assertEqual(set(schema["required"]), set(self.args))
            self.assertFalse(schema["additionalProperties"])
            if status == "passed":
                invalid = await session.call_tool("agent_run", dict(self.args, file=str(entry)))
                self.assertTrue(invalid.isError)
                self.assertIsNone(invalid.structuredContent)
                self.assertFalse((entry.parent / "output" / "agent-demo").exists())
            result = await session.call_tool("agent_run", self.args)
            self.assertEqual(result.isError, status != "passed", result)
            self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
            return result.structuredContent

    def compare(self, steps, status, reason=None):
        for name in ("cli", "sdk", "mcp"):
            with self.subTest(entry=name):
                entry = self.fixture(name, steps)
                if name == "cli":
                    receipt = self.cli(entry, status)
                elif name == "sdk":
                    receipt = run_plan(entry, **self.args)
                else:
                    receipt = asyncio.run(self.mcp(entry, status))
                output = entry.parent / "output"
                directory = output / "agent-demo"
                self.assertEqual(set(receipt), {"version", "request_id", "status", "output_dir", "error"})
                self.assertEqual(receipt["version"], 1)
                self.assertEqual(receipt["request_id"], "demo")
                self.assertEqual(receipt["status"], status, receipt)
                if status != "passed":
                    self.assertTrue(receipt["error"])
                if status == "rejected":
                    self.assertIn(reason, receipt["error"])
                    self.assertIsNone(receipt["output_dir"])
                    self.assertFalse(directory.exists())
                    self.assertFalse((output / "json/label.json").exists())
                    continue
                self.assertEqual(Path(receipt["output_dir"]), directory)
                result = read(directory / "result.json")
                self.assertEqual(result["status"], status)
                self.assertEqual(Path(result["plan_path"]), entry)
                self.assertEqual(result["error"], receipt["error"])
                items = []
                if status == "passed":
                    self.assertIsNone(receipt["error"])
                    self.assertEqual(read(output / "json/label.json"), "本次写入")
                    items.append(dict(type="json", relative_path="json/label.json", append=False))
                self.assertEqual(read(directory / "write_receipts.json"), dict(items=items, truncated=False))

    def test_uncertain_receipt_never_retries(self):
        entry = self.fixture("lost", [self.write])
        valid = dict(version=1, request_id="demo", status="passed", error=None,
                     output_dir=str(entry.parent / "output/agent-demo"))
        for stdout, code in [
            (b"", 0), (b"bad", 0), (json.dumps(valid).encode(), 1),
            (json.dumps(dict(valid, request_id="other")).encode(), 0),
            (json.dumps(dict(valid, output_dir="other")).encode(), 0),
        ]:
            with patch("ai_automate_contro.agent.subprocess.Popen") as start:
                start.return_value.communicate.return_value = (stdout, None)
                start.return_value.returncode = code
                self.assertEqual(run_plan(entry, **self.args)["status"], "unknown")
                start.assert_called_once()

    def test_cancelled_call_retains_slot(self):
        entry = self.fixture("serial", [dict(action="sleep", seconds=2), self.write])
        asyncio.run(self.cancel_in_flight(entry))

    async def cancel_in_flight(self, entry):
        from mcp import StdioServerParameters, types
        from mcp.client.stdio import stdio_client
        from mcp.shared.message import SessionMessage

        server = StdioServerParameters(command=sys.executable,
            args=[str(ROOT / "cplan.py"), "mcp", "--file", str(entry)],
            env={"AI_AUTOMATE_PROJECT_ROOT": str(self.root)})
        async with asyncio.timeout(45), stdio_client(server) as (reader, writer):
            async def send(method, params, **extra):
                data = dict(jsonrpc="2.0", method=method, params=params, **extra)
                await writer.send(SessionMessage(types.JSONRPCMessage.model_validate(data)))

            await send("initialize", dict(protocolVersion=types.LATEST_PROTOCOL_VERSION,
                       capabilities={}, clientInfo=dict(name="serial-test", version="1")), id=1)
            self.assertEqual((await reader.receive()).message.root.id, 1)
            await send("notifications/initialized", {})
            await send("tools/call", dict(name="agent_run", arguments=self.args), id=2)
            first = entry.parent / "output/agent-demo"
            while not (first / "state.json").exists():
                await asyncio.sleep(0.05)
            await send("notifications/cancelled", dict(requestId=2, reason="client stopped waiting"))
            await send("tools/call", dict(name="agent_run", arguments=dict(self.args, request_id="next")), id=3)
            while True:
                reply = (await reader.receive()).message.root
                if getattr(reply, "id", None) == 3:
                    self.assertEqual(reply.result["structuredContent"]["status"], "passed")
                    break
            second = entry.parent / "output/agent-next"
            self.assertEqual(read(first / "result.json")["status"], "passed")
            self.assertLessEqual(read(first / "result.json")["finished_at"],
                                 read(second / "result.json")["started_at"])

    def test_success(self):
        self.compare([self.write], "passed")

    def test_failed_action(self):
        self.compare([dict(action="variable", type="copy", source="missing", target="value")], "failed")

    def test_nested_confirmation(self):
        loop = dict(action="foreach", items=[1], steps=[dict(action="manual_confirm", prompt="stop")])
        self.compare([self.write, loop], "rejected", "manual_confirm")

    def test_duplicate_across_entries(self):
        entry = self.fixture("shared", [self.write])
        first = self.cli(entry, "passed")
        report = Path(first["output_dir"]) / "result.json"
        original = report.read_bytes()
        self.args["variables"]["label"] = "重复写入"
        for receipt in (run_plan(entry, **self.args), asyncio.run(self.mcp(entry, "rejected"))):
            self.assertEqual(receipt["status"], "rejected", receipt)
            self.assertIsNone(receipt["output_dir"])
        self.assertEqual(report.read_bytes(), original)
        self.assertEqual(read(entry.parent / "output/json/label.json"), "本次写入")

    def test_resolved_root(self):
        entry = self.fixture("root", [self.write])
        config = self.root / "plans/config.json"
        config.write_text('{"post_run_inspection":{"enabled":true}}', encoding="utf-8")
        receipt = asyncio.run(self.mcp(entry, "rejected", check_root=True))
        self.assertEqual(receipt["status"], "rejected", receipt)
        self.assertIn("post_run_inspection", receipt["error"])
        self.assertFalse((entry.parent / "output/json/label.json").exists())


if __name__ == "__main__":
    unittest.main()
