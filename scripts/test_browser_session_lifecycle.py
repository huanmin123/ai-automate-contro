"""Exercise termination paths with an isolated MCP server and Chromium."""

import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp import StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.shared.message import SessionMessage


ROOT = Path(__file__).resolve().parents[1]


class Lifecycle(unittest.TestCase):
    def test_cancel_in_batch(self):
        asyncio.run(self.exercise(cancel=True))

    def test_idle(self):
        asyncio.run(self.exercise(cancel=False))

    async def exercise(self, cancel):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            package = root / "record"
            output = package / "output/session"
            page = root / "local.html"
            page.write_text("""<input id="name" oninput="setTimeout(()=>document.getElementById('cover').remove(),1500)">
                <button id="next">Next</button><button id="last">Last</button>
                <div id="cover" style="position:fixed;left:185px;right:0;top:0;height:80px"></div>""", encoding="utf-8")
            args = [str(ROOT / "cplan.py"), "mcp-browser", "--url", page.as_uri(), "--path", str(package)]
            if not cancel:
                args = ["-c", "from ai_automate_contro.app import agent_browser; "
                        "agent_browser.IDLE_SECONDS=0.3; from ai_automate_contro.app.entrypoints import cplan; cplan()",
                        *args[1:]]
            server = StdioServerParameters(command=sys.executable, args=args, cwd=root,
                env={"PYTHONPATH": str(ROOT / "src"), "AI_AUTOMATE_PROJECT_ROOT": str(root)})
            async with asyncio.timeout(45), stdio_client(server) as (reader, writer):
                async def send(method, params, **extra):
                    data = dict(jsonrpc="2.0", method=method, params=params, **extra)
                    await writer.send(SessionMessage(types.JSONRPCMessage.model_validate(data)))

                async def receive(number):
                    while True:
                        reply = (await reader.receive()).message.root
                        if getattr(reply, "id", None) == number:
                            return reply.result

                async def call(number, name, **args):
                    await send("tools/call", dict(name=name, arguments=dict(request_id=f"r{number}", **args)), id=number)

                await send("initialize", dict(protocolVersion=types.LATEST_PROTOCOL_VERSION,
                           capabilities={}, clientInfo=dict(name="lifecycle", version="1")), id=1)
                await receive(1)
                await send("notifications/initialized", {})
                await call(2, "browser_open")
                self.assertFalse((await receive(2))["isError"])
                state = output / "state.json"
                if cancel:
                    await call(3, "browser_observe")
                    items = (await receive(3))["structuredContent"]["elements"]
                    refs = {item.get("id"): item["ref"] for item in items}
                    await call(4, "browser_batch", actions=[
                        dict(op="fill", ref=refs["name"], value="one"),
                        dict(op="click", ref=refs["next"]),
                        dict(op="click", ref=refs["last"]),
                    ])
                    while (json.loads(state.read_text(encoding="utf-8")).get("current_step") or {}).get("step") != 4:
                        await asyncio.sleep(0.02)
                    await send("notifications/cancelled", dict(requestId=4, reason="stop waiting"))
                else:
                    while json.loads(state.read_text(encoding="utf-8"))["status"] != "stopped":
                        await asyncio.sleep(0.05)
                await call(5, "browser_save_plan")
                self.assertTrue((await receive(5))["isError"])
                record = json.loads(state.read_text(encoding="utf-8"))
                self.assertIn(record["status"], ("stopped", "failed"))
                self.assertFalse((package / "plan.json").exists())
                if cancel:
                    self.assertEqual(record["current_step"]["step"], 4)
                    self.assertTrue((output / "request-r4.json").is_file())


if __name__ == "__main__":
    unittest.main()
