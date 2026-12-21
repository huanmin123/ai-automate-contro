"""Local stdio adapter. The host, not tool arguments, chooses the plan."""

from __future__ import annotations

import json
from pathlib import Path
import sys

from ai_automate_contro.agent import _run_plan
from ai_automate_contro.app.agent_run import REQUEST_ID_PATTERN


def serve(root: Path, entry: Path) -> int:
    if getattr(sys, "frozen", False):
        raise ValueError("MCP 需要 Python 环境和 mcp 可选依赖。")
    if entry.name != "plan.json" or not entry.is_file():
        raise ValueError(f"请指定可信包的 plan.json：{entry}")
    try:
        import anyio
        from mcp import types
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        raise RuntimeError("请在本项目安装 MCP 依赖：python -m pip install -e '.[mcp]'") from exc

    server = Server("cplan")
    lock = anyio.Lock()

    @server.list_tools()
    async def list_tools():
        return [types.Tool(
            name="agent_run",
            description=(
                f"运行宿主绑定的 {entry.parent.name}/plan.json，可能有外部副作用。"
                "传入独立请求 ID 和已声明的变量。状态未知时先核查，禁止自动重试。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "pattern": f"^{REQUEST_ID_PATTERN}$"},
                    "variables": {"type": "object", "additionalProperties": {"type": ["string", "number", "boolean"]}},
                },
                "required": ["request_id", "variables"],
                "additionalProperties": False,
            },
        )]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name != "agent_run":
            raise ValueError(f"未知工具：{name}")
        async with lock:
            # Don't let a cancelled request release the slot while cplan is running.
            receipt = await anyio.to_thread.run_sync(
                _run_plan, entry, root, arguments["request_id"], arguments["variables"],
                abandon_on_cancel=False,
            )
        # Deliver deferred cancellation before the SDK tries to reply a second time.
        await anyio.lowlevel.checkpoint_if_cancelled()
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))],
            structuredContent=receipt,
            isError=receipt["status"] != "passed",
        )

    async def main():
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(main)
    return 0
