"""Offline checks for the empty screen, tool feedback and per-turn clock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ai_automate_contro.client import textual_app
from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.presentation import client_version
from ai_automate_contro.client.textual_app import AICTextualApp, Composer, ToolBlock


async def check_presentation() -> dict[str, Any]:
    checks: dict[str, bool] = {}

    class Backend(FakeAgentBackend):
        async def status_snapshot(self) -> dict[str, Any]:
            return {"service": "local", "thread_id": "demo"}

        async def stream(self, message: str) -> AsyncIterator[ClientEvent]:
            checks["start"] = "0:00" in status() and "正在思考" in status()
            yield ClientEvent("tool_started", title="inspect_web_page", text="(url=example.org)")
            checks["running"] = "正在检查网页" in status() and "Esc 中断" in status()
            yield ClientEvent("tool_finished", title="inspect_web_page", text="title=示例 url=example.org")
            checks["compact"] = app.query_one(ToolBlock).text == "已检查网页  ·  示例 · example.org"
            yield ClientEvent("assistant_delta", text="已完成")
            clock.return_value += 65
            app._tick_thinking_indicator()
            checks["reply"] = "正在回复" in status() and "1:05" in status()
            yield ClientEvent("assistant_done")

    app = AICTextualApp(Backend(), project_root=Path("示例项目"))
    report = textual_app._format_client_status_snapshot(
        {
            "thread_id": "demo", "model": "model-A", "pending_approval": True, "pending_attachments": 1,
            "context_state": {"current_plan_path": "示例/plan.json", "latest_output_dir": "output/test"},
            "last_error": "请求失败", "estimated_tokens": 0,
        },
        queued_count=2, busy=False,
    )
    checks["status"] = (
        all(item in report for item in (
            "等待审批", "排队 2 条", "图片 1 张", "model-A", "工作区", "示例/plan.json", "output/test",
            "上下文", "0 token", "请求失败",
        ))
        and not any(item in report for item in ("调试目录", "未知", "就绪", "<无>"))
    )

    def status() -> str:
        return str(app.query_one("#status").content)

    async with app.run_test(size=(88, 24)) as pilot:
        await pilot.pause()
        welcome = app.query_one("#welcome")
        checks["cold"] = (
            welcome.display and all(word in str(welcome.content) for word in ("AIC", "local", "demo", "/sessions"))
            and not app._transcript_records and app.query_one(Composer).has_focus
        )
        checks["identity"] = (
            bool(client_version()) and f"v{client_version()}" in str(welcome.content)
            and str(app.project_root) in str(welcome.content)
        )
        await pilot.resize_terminal(36, 12)
        await pilot.pause()
        checks["small"] = not welcome.display and app.query_one("#status").region.bottom <= 12
        await pilot.resize_terminal(88, 24)
        await pilot.pause()
        checks["restore"] = welcome.display
        await pilot.press("a")
        checks["typing"] = not welcome.display
        with patch.object(textual_app, "monotonic", return_value=100.0) as clock:
            await pilot.press("enter")
            await pilot.pause()
        checks["done"] = not welcome.display and app._turn_started_at is None and status().startswith("就绪")
        checks["export"] = any(
            role == "tool" and "inspect_web_page" in text and "title=示例" in text
            for role, text in app._transcript_records
        )
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="run_plan", text="error=找不到窗口", data={"ok": False},
        ))
        failed = list(app.query(ToolBlock))[-1]
        checks["failed"] = "运行计划失败" in failed.text and "找不到窗口" in failed.text
        await app._handle_client_event(ClientEvent("tool_finished", title="custom_action", text="ok"))
        checks["unknown"] = "custom_action" in list(app.query(ToolBlock))[-1].text
        await app._handle_local_command("/clear")
        await pilot.pause()
        checks["clear"] = welcome.display and not app._transcript_records
    return {"name": "textual_client_presentation", "passed": all(checks.values()), "detail": checks}
