"""Offline checks for per-group detail toggles and compact tool results."""

from __future__ import annotations

from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, Composer, ToolBlock
from ai_automate_contro.client.transcript import PAGE_SIZE


async def check_tools() -> dict[str, Any]:
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    checks: dict[str, bool] = {}
    async with app.run_test(size=(58, 24)) as pilot:
        composer = app.query_one(Composer)
        composer.text = "保留输入"
        transcript = app._transcript
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="read_project_file_slice", text="lines=3 path=项目 文档.md",
            data={"result": {"text": "详情标记"}},
        ))
        await app._handle_client_event(ClientEvent("tool_finished", title="grep_project_text", text="matches=2"))
        await pilot.pause()
        first, second = app.query(ToolBlock)
        checks["compact"] = (
            "项目 文档.md · 3 行" in first.text and "2 处匹配" in second.text
            and first.region.height == second.region.height == 1 and "▸" in str(first.content)
        )
        records = list(app._transcript_records)
        await pilot.click(first)
        await pilot.pause()
        checks["local"] = first.expanded and "详情标记" in first.text and not second.expanded
        checks["export"] = records == app._transcript_records and "lines=3" in records[0][1]
        checks["draft"] = composer.has_focus and composer.text == "保留输入"
        await pilot.click(first)
        await pilot.pause()
        checks["collapse"] = not first.expanded and first.region.height == 1
        await pilot.click(first)
        for i in range(PAGE_SIZE * 4):
            await app._add_message(str(i), role="user")
        await pilot.pause(0.15)
        checks["archived"] = not transcript.query(ToolBlock)
        transcript.scroll_home(animate=False)
        await pilot.pause(0.15)
        restored, other = app.query(ToolBlock)
        checks["restored"] = restored.expanded and "详情标记" in restored.text and not other.expanded
        await app._handle_local_command("/details")
        await pilot.pause()
        checks["all"] = restored.expanded and other.expanded
        await app._handle_local_command("/details")
        await pilot.pause()
        checks["reset"] = not restored.expanded and not other.expanded
        await app._clear_transcript()
        await app._handle_client_event(ClientEvent("tool_started", title="run_plan"))
        await pilot.pause()
        live = app.query_one(ToolBlock)
        await pilot.click(live)
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="run_plan", text="error=失败标记", data={"ok": False},
        ))
        await app._handle_client_event(ClientEvent("tool_finished", title="run_plan", text="ok=true"))
        await pilot.pause()
        checks["live"] = live.expanded and "失败标记" in live.text and live.has_class("tool-failed")
        await pilot.click(live)
        await pilot.pause()
        checks["failure"] = not live.expanded and "失败 1" in live.text and "失败标记" in live.text
    return {"name": "textual_client_tool_groups", "passed": all(checks.values()), "detail": checks}
