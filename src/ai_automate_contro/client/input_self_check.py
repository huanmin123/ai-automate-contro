"""Offline interaction checks for the Textual composer and its keyboard routing."""

from __future__ import annotations

from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, CommandPalette, Composer


async def check_input_interactions() -> dict[str, Any]:
    from ai_automate_contro.client.self_check import (
        IdleActiveWaitBackend,
        InterruptibleBackend,
        PendingApprovalEndingBackend,
        _wait_until_idle,
    )

    checks: dict[str, bool] = {}
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    async with app.run_test(size=(36, 24)) as pilot:
        composer = app.query_one(Composer)
        for text in ("第一条", "第二条", "第二条", "/plan", "[图片 #1] 附件"):
            composer.text = text
            await pilot.press("enter")
            await _wait_until_idle(app, pilot)
        composer.text = "输入草稿"
        composer.move_cursor((0, 2))
        await pilot.press("up")
        checks["recall"] = composer.text == "第二条"
        await pilot.press("up")
        checks["deduplicate"] = composer.text == "第一条"
        await pilot.press("down", "down")
        checks["draft"] = composer.text == "输入草稿" and composer.cursor_location == (0, 2)
        composer.text = "中文" * 30
        composer.move_cursor((0, len(composer.text)))
        await pilot.press("up")
        checks["visual_cursor"] = composer.text == "中文" * 30 and composer.cursor_location[1] < len(composer.text)
        for width in (36, 100, 40, 80):
            await pilot.resize_terminal(width, 24)
            await pilot.pause()
            checks[f"wrap_{width}"] = composer.size.height == composer.wrapped_document.height
        composer.clear()
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "different"}))
        await pilot.press("up")
        checks["thread_isolation"] = not composer.text
        app._queue.append("待处理文本")
        app._sync_queue_panel()
        composer.text = "多行\n" * 7 + "结尾"
        for height in (12, 10, 8, 24):
            await pilot.resize_terminal(36, height)
            await pilot.pause()
            checks[f"height_{height}"] = (
                app.query_one("#transcript").region.height >= 3
                and app.query_one("#pending_queue_panel").region.height == 1
                and app.query_one("#status").region.bottom <= height
                and composer.size.height == (8 if height == 24 else {12: 4, 10: 2, 8: 3}[height])
            )
        composer.clear()
        await pilot.resize_terminal(36, 8)
        await pilot.press("slash", "down", "down", "down", "down", "down")
        palette = app.query_one(CommandPalette)
        checks["short_menu"] = (
            palette.selected_command() in palette.visible_commands()
            and app.query_one("#transcript").region.height >= 3
            and app.query_one("#status").region.bottom <= 8
        )

    for name, backend in (
        ("working", InterruptibleBackend()),
        ("wait", IdleActiveWaitBackend()),
        ("approval", PendingApprovalEndingBackend()),
    ):
        app = AICTextualApp(backend)
        async with app.run_test(size=(60, 18)) as pilot:
            composer = app.query_one(Composer)
            if name != "wait":
                composer.text = "开始"
                await pilot.press("enter")
            await pilot.press("slash")
            checks[f"{name}_hint"] = "Esc 收起" in str(app.query_one("#status").content)
            await pilot.press("escape")
            checks[f"{name}_dismiss"] = (
                not app.query_one(CommandPalette).display and composer.text == "/"
                and "Esc 收起" not in str(app.query_one("#status").content)
                and not any("Esc 已请求" in text for _, text in app._transcript_records)
            )
            if name == "working":
                checks["working_undisturbed"] = app._busy and backend.interrupt_calls == 0
            if name == "wait":
                checks["wait_undisturbed"] = backend.pending and not backend.confirm_messages
            await pilot.press("escape")
            if name == "working":
                checks["interrupt"] = backend.interrupt_calls == 1
            elif name == "wait":
                checks["cancel_wait"] = backend.confirm_messages == ["停止"]
            else:
                checks["reject"] = sum("Esc 已请求取消" in text for _, text in app._transcript_records) == 1
    return {"name": "textual_client_input_interactions", "passed": all(checks.values()), "detail": checks}
