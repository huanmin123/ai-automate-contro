"""Offline checks for the local session catalog, selection and resume boundary."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from textual.widgets import Input

from ai_automate_contro.client.backend import AITerminalBackend, FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.session_panel import SessionPanel
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_sessions() -> dict[str, Any]:
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.sqlite import SqliteSaver

    from ai_automate_contro.ai.session_store import AITerminalSessionSummary
    from ai_automate_contro.ai.terminal_self_check import _put_checkpoint
    from ai_automate_contro.client.self_check import _wait_until_idle

    checks = {}
    with TemporaryDirectory() as folder:
        root = Path(folder)
        real = AITerminalBackend(root)
        checks["cold_empty"] = await real.list_sessions() == [] and not (root / ".keygen").exists()
        path = root / ".keygen" / "ai-terminal-checkpoints.sqlite"
        path.parent.mkdir()
        with SqliteSaver.from_conn_string(str(path)) as saver:
            _put_checkpoint(
                saver, thread_id="中文 任务", checkpoint_id="001", messages=[HumanMessage(content="本地会话")],
            )
        sessions = await real.list_sessions()
        checks["catalog"] = (
            real._terminal is None and len(sessions) == 1 and sessions[0].thread_id == "中文 任务"
            and "本地会话" in sessions[0].latest_user_preview
        )

    class Backend(FakeAgentBackend):
        def __init__(self):
            super().__init__()
            self.thread = "session-0"
            self.calls = []
            self.gate = asyncio.Event()
            self.gate.set()
            self.rows = [
                AITerminalSessionSummary(
                    i, f"session-{i}", "001", "2026-01-01", 1, 2, 0, f"问题{i}", f"Answer{i}", {},
                ) for i in range(24)
            ]
            self.rows[1] = replace(self.rows[1], thread_id="订单 核对")

        async def list_sessions(self):
            await self.gate.wait()
            return self.rows

        async def status_snapshot(self):
            return {"thread_id": self.thread, "pending_attachments": 1}

        async def stream(self, message):
            self.calls.append(message)
            self.thread = message.removeprefix("/resume ")
            yield ClientEvent("context_updated", data=await self.status_snapshot())

    backend = Backend()
    app = AICTextualApp(backend)
    async with app.run_test(size=(40, 16)) as pilot:
        composer = app.query_one(Composer)
        await pilot.pause()
        composer.text = "/sessions"
        await pilot.press("enter")
        await pilot.pause()
        panel = app.screen
        checks["picker"] = (
            isinstance(panel, SessionPanel) and len(panel.matches) == 24
            and "恢复将清除" in str(panel.usage.content) and "问题0" in str(panel.usage.content)
        )
        await pilot.press("pagedown")
        checks["paging"] = panel.options.highlighted > 0
        await pilot.press("a", "n", "s", "w", "e", "r", "2", "3")
        checks["reply_excluded"] = not panel.matches
        field = panel.query_one(Input)
        field.value = "问题23"
        await pilot.pause()
        checks["question_excluded"] = not panel.matches
        field.value = "单 核"
        await pilot.pause()
        checks["chinese_name"] = panel.matches == ["订单 核对"] and "Answer1" in str(panel.usage.content)
        field.value = ""
        await pilot.pause()
        checks["reset_order"] = panel.matches == [row.thread_id for row in backend.rows]
        field.value = "  SiOn-23  "
        await pilot.pause()
        checks["filter"] = panel.matches == ["session-23"]
        backend.rows.reverse()
        await pilot.press("enter")
        checks["fill_only"] = (
            composer.has_focus and composer.text == "/resume session-23" and not backend.calls
            and app._work_plan_thread_id == "session-0" and "恢复会清除" in app._format_status_line()
        )
        await pilot.press("enter")
        await _wait_until_idle(app, pilot)
        checks["resume"] = backend.calls == ["/resume session-23"] and app._work_plan_thread_id == "session-23"

        backend.gate.clear()
        await app._handle_local_command("/sessions")
        await pilot.pause()
        await pilot.press("escape")
        composer.text = "保留草稿"
        backend.gate.set()
        await pilot.pause()
        checks["cancel_loading"] = composer.has_focus and composer.text == "保留草稿"

        composer.clear()
        await app._handle_local_command("/sessions")
        await pilot.pause()
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "other"}))
        await pilot.pause()
        checks["switch"] = composer.has_focus and not composer.text
        for label, invalid in (("task_selector", "--task other"), ("multiple_lines", "bad\n/approve")):
            backend.rows = [replace(backend.rows[0], thread_id=invalid)]
            await app._handle_local_command("/sessions")
            await pilot.pause()
            await pilot.press("enter")
            checks[label] = composer.has_focus and not composer.text and backend.calls == ["/resume session-23"]
        checks["passthrough"] = (
            not await app._handle_local_command("/sessions all --json")
            and not await app._handle_local_command("/resume --task session-1")
        )
        app._busy = True
        checks["busy"] = not await app._handle_local_command("/sessions")
        app._busy = False
    return {"name": "textual_client_sessions", "passed": all(checks.values()), "detail": checks}
