"""Offline search, navigation and context invalidation checks."""

from __future__ import annotations

from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.search_panel import SearchPanel
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_search() -> dict[str, Any]:
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    checks: dict[str, bool] = {}
    async with app.run_test(size=(40, 16)) as pilot:
        composer = app.query_one(Composer)
        composer.text = "/help"
        await pilot.press("enter")
        panel = app.screen
        checks["help"] = isinstance(panel, SearchPanel) and not panel.contextual
        await pilot.press("pagedown")
        await pilot.pause()
        options = panel.options
        page_end = options.highlighted
        checks["page_down"] = page_end > 0 and (
            options.scroll_y <= options.highlighted < options.scroll_y + options.size.height
        )
        await pilot.press("pageup")
        checks["page_up"] = options.highlighted < page_end
        await pilot.press("v", "e", "r", "i")
        checks["usage"] = options.option_count == 1 and "/verify confirm" in str(panel.usage.content)
        await pilot.press("enter")
        checks["command_only"] = composer.has_focus and composer.text == "/verify " and not app._queue

        await pilot.resize_terminal(88, 24)
        app._backend_status = {"thread_id": "a"}
        app._sync_work_plan_from_status()
        for entry in ("Build\n第二行", "其他输入", "/sessions", "[图片 #1]"):
            app._prompt_history.remember(entry)
        composer.text = "保留草稿"
        composer.move_cursor((0, 2))
        await pilot.press("ctrl+r", "z", "enter")
        checks["no_match"] = isinstance(app.screen, SearchPanel) and not app.screen.matches
        await pilot.press("escape")
        checks["draft"] = composer.has_focus and composer.text == "保留草稿" and composer.cursor_location == (0, 2)
        await pilot.press("ctrl+r", "b", "enter")
        checks["history_only"] = composer.text == "Build\n第二行" and not app._transcript_records
        await pilot.press("ctrl+r")
        checks["filtered"] = app.screen.matches == ["其他输入", "Build\n第二行"]
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "b"}))
        await pilot.pause()
        checks["switch"] = composer.has_focus and not app._prompt_history.snapshot()

        app._backend_status.update(pending_approval=True, pending_approval_kind="tool_approval")
        await app._handle_local_command("/help")
        await pilot.pause()
        checks["contextual"] = isinstance(app.screen, SearchPanel) and app.screen.contextual
        await app._handle_client_event(ClientEvent("context_updated", data={"pending_approval": False}))
        await pilot.pause()
        checks["expired"] = composer.has_focus and composer.text == "Build\n第二行"
    return {"name": "textual_client_search", "passed": all(checks.values()), "detail": checks}
