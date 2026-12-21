"""Shared transport for local, serialized MCP tool calls."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Awaitable, Callable

from ai_automate_contro.app.agent_run import REQUEST_ID_PATTERN


def schema(fields: dict, optional: tuple = ()) -> dict:
    properties = {"request_id": {"type": "string", "pattern": f"^{REQUEST_ID_PATTERN}$"}, **fields}
    return {
        "type": "object", "properties": properties, "additionalProperties": False,
        "required": [key for key in properties if key not in optional],
    }


def serve_tools(server_name: str, tools: dict[str, tuple[str, dict]],
                call: Callable[[str, dict], Awaitable[dict]]) -> int:
    if getattr(sys, "frozen", False):
        raise ValueError("MCP 需要 Python 环境和 mcp 可选依赖。")
    try:
        import anyio
        from mcp import types
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        raise RuntimeError("请安装 MCP 依赖：python -m pip install -e '.[mcp]'") from exc

    server = Server(server_name)
    lock = anyio.Lock()

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=description, inputSchema=spec)
                for name, (description, spec) in tools.items()]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in tools or not re.fullmatch(REQUEST_ID_PATTERN, arguments["request_id"]):
            raise ValueError("无效的工具或请求编号。")
        async with lock:
            reply = await call(name, arguments)
            await anyio.lowlevel.checkpoint_if_cancelled()
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(reply, ensure_ascii=False, separators=(",", ":")))],
            structuredContent=reply, isError=reply["status"] != "passed",
        )

    async def main():
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(main)
    return 0
