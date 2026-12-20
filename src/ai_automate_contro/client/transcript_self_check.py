from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.search_panel import SearchPanel
from ai_automate_contro.client.textual_app import AICTextualApp, Composer, MessageBlock, ToolBlock
from ai_automate_contro.client.transcript import PAGE_SIZE, Transcript


async def check_transcript_window() -> dict[str, Any]:
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    checks: dict[str, bool] = {}
    mounted = {}
    # Scrolling to an archived page takes separate layout, mount and paint frames.
    async with app.run_test(size=(60, 20)) as pilot:
        transcript = app.query_one(Transcript)

        def visible() -> list[str]:
            return [
                block.text
                for block in transcript.query(MessageBlock)
                if block.region.overlaps(transcript.content_region)
            ]

        await app._handle_client_event(ClientEvent("tool_started", title="read"))
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="read", text="已读取", data={"result": {"value": "detail-marker"}},
        ))
        messages = [f"历史[{index:03}] " + "折行" * 11 for index in range(320)]
        for index, text in enumerate(messages, 1):
            await app._add_message(text, role="user")
            if index in (128, len(messages)):
                # Tail layout can precede the after-refresh callback and
                # asynchronous removal of pages outside the new window.
                for _ in range(30):
                    await pilot.pause(0.025)
                    if (
                        not transcript._window_pending
                        and len(transcript.children) == len(transcript._pages)
                        and transcript.is_vertical_scroll_end and text in visible()
                    ):
                        break
                mounted[index] = len(transcript.query(MessageBlock))
        checks["bounded"] = all(0 < count <= 3 * PAGE_SIZE for count in mounted.values())
        checks["tail"] = transcript.is_vertical_scroll_end and messages[-1] in visible()
        checks["unmounted"] = not transcript.query(ToolBlock)
        await app._handle_local_command("/details")
        await pilot.pause(0.10)
        transcript.scroll_home(animate=False)
        await pilot.pause(0.10)
        checks["restore"] = messages[0] in visible() and "detail-marker" in transcript.query_one(ToolBlock).text
        transcript.scroll_to(y=transcript.max_scroll_y // 2, animate=False)
        await pilot.pause(0.10)
        before = visible()
        checks["middle"] = bool(before) and len(transcript.query(MessageBlock)) <= 5 * PAGE_SIZE
        # Align the viewport with a blank separator just before a message.
        target = next(block for block in transcript.query(MessageBlock) if block.text == before[1])
        transcript.scroll_to(y=transcript._row(target) - 1, animate=False)
        await pilot.pause(0.1)
        before = visible()
        await pilot.resize_terminal(36, 14)
        await pilot.pause(0.10)
        checks["resize"] = bool(before) and before[0] == visible()[0]
        await app._handle_client_event(ClientEvent("assistant_delta", text="最新片段"))
        await app._handle_client_event(ClientEvent("assistant_done"))
        await pilot.pause(0.10)
        checks["reading"] = bool(before) and before[0] in visible()
        await app._show_query("查询开头\n" + "内容\n" * 40)
        # Restoring a remote page may require several layout and paint frames.
        for _ in range(30):
            await pilot.pause(0.025)
            reply = list(transcript.query(MessageBlock))[-1]
            if reply.text.startswith("查询开头") and reply.region.y == transcript.content_region.y:
                break
        checks["query"] = reply.text.startswith("查询开头") and reply.region.y == transcript.content_region.y
        await pilot.press("alt+end")
        await pilot.pause(0.10)
        checks["return"] = transcript.is_vertical_scroll_end
        with TemporaryDirectory() as directory:
            export = app._export_transcript(str(Path(directory) / "history.md")).read_text(encoding="utf-8")
            copy = app._write_last_assistant_message(str(Path(directory) / "last.md")).read_text(encoding="utf-8")
        checks["export"] = all(text in export for text in messages) and "detail-marker" in export
        checks["copy"] = copy == "最新片段\n"
        # A tall viewport can span several archived pages at once.
        await pilot.resize_terminal(120, 84)
        transcript.scroll_to(y=transcript.max_scroll_y // 2, animate=False)
        await pilot.pause(0.2)
        window = visible()
        start = messages.index(window[0]) if window else 0
        checks["tall_window"] = len(window) > 2 * PAGE_SIZE and window == messages[start:start + len(window)]
        await pilot.resize_terminal(36, 14)
        transcript.scroll_home(animate=False)
        await app._clear_transcript()
        await app._add_message("清屏后\n" * 40, role="user")
        await pilot.pause(0.10)
        checks["reset"] = (
            transcript.is_vertical_scroll_end and not transcript.latest.display and len(app._transcript_records) == 1
            and [block.text for block in transcript.query(MessageBlock)] == ["清屏后\n" * 40]
        )
        await app._clear_transcript()
        await app._show_query("清屏查询\n" * 40)
        await pilot.pause(0.15)
        checks["reset_query"] = transcript.scroll_y == 0 and transcript.max_scroll_y > 0
        await app._clear_transcript()
        await app._add_message("清屏滚动\n" * 40, role="user")
        transcript.scroll_home(animate=False)
        await pilot.pause(0.15)
        checks["reset_scroll"] = transcript.scroll_y == 0 and transcript.max_scroll_y > 0
        # Several pages may remain live while the user follows the tail.
        # No scroll or new message should be needed to retire a finished page.
        await app._clear_transcript()
        for page in range(112 // PAGE_SIZE):
            if page == 0:
                for _ in range(2):
                    await app._handle_client_event(ClientEvent("tool_started", title="batch"))
            elif page == 1:
                await app._handle_client_event(ClientEvent("assistant_delta", text="延期回复"))
            elif page == 2:
                await app._handle_client_event(ClientEvent("tool_started", title="other"))
            else:
                await app._add_message(f"页 {page}", role="user")
            for row in range(PAGE_SIZE - 1):
                duplicate = row == 3 and page in (2, 5)
                await app._add_message("重复 match" if duplicate else f"消息 {page}-{row}", role="user")
        await pilot.pause(0.15)
        await app._handle_client_event(ClientEvent("tool_finished", title="batch", text="第一项"))
        await pilot.pause(0.10)
        checks["live_pages"] = {0, 1, 2}.issubset(transcript._pages)
        await app._handle_client_event(ClientEvent("tool_finished", title="batch", text="第二项"))
        await app._handle_client_event(ClientEvent("assistant_done"))
        await pilot.pause(0.15)
        checks["retire_finished"] = {0, 1}.issubset(transcript._archived) and 2 in transcript._pages
        app._mark_active_tools_interrupted()
        await pilot.pause(0.10)
        checks["retire_interrupted"] = 2 in transcript._archived and transcript.is_vertical_scroll_end
        transcript.scroll_home(animate=False)
        await pilot.pause(0.15)
        checks["finished_history"] = all(label in transcript.query_one(ToolBlock).text for label in ("第一项", "第二项"))
        composer = app.query_one(Composer)
        composer.text = "保留草稿"
        await pilot.press("ctrl+f")
        checks["lazy_search"] = isinstance(app.screen, SearchPanel) and len(app.screen.matches) == 50
        await pilot.press("z", "enter")
        checks["empty_search"] = isinstance(app.screen, SearchPanel) and not app.screen.matches
        await pilot.press("escape")
        checks["cancel_search"] = composer.has_focus and composer.text == "保留草稿"
        await app._handle_client_event(ClientEvent("assistant_delta", text="live"))
        await pilot.press("ctrl+f", "m", "a", "t", "down")
        await pilot.resize_terminal(46, 18)
        await app._handle_client_event(ClientEvent("assistant_delta", text="追加"))
        await pilot.press("enter")
        await pilot.pause(0.25)
        checks["search_jump"] = visible()[:2] == ["重复 match", "消息 2-4"] and composer.text == "保留草稿"
        await app._handle_client_event(ClientEvent("assistant_done"))
        await pilot.pause(0.10)
        checks["search_reading"] = visible()[:1] == ["重复 match"]
        await pilot.press("alt+end", "ctrl+f", "l", "i", "v", "e")
        checks["search_reply"] = isinstance(app.screen, SearchPanel) and len(app.screen.matches) == 1
        transcript.reveal_message(4)
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "first"}))
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "second"}))
        await pilot.pause(0.2)
        checks["search_switch"] = (
            composer.has_focus and not app._message_locations and transcript.is_vertical_scroll_end
        )
        await app._add_message("新会话", role="user")
        await pilot.press("ctrl+f")
        await app._clear_transcript()
        await pilot.pause()
        checks["search_clear"] = composer.has_focus and not app._message_locations and not transcript._pages
    return {
        "name": "textual_client_transcript_window",
        "passed": all(checks.values()),
        "detail": {"mounted": mounted, "checks": checks},
    }
