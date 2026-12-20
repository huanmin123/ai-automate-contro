from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, MessageBlock, ToolBlock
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
        messages = [f"历史[{index:03}] " + "折行" * 11 for index in range(20 * PAGE_SIZE)]
        for index, text in enumerate(messages, 1):
            await app._add_message(text, role="user")
            if index in (8 * PAGE_SIZE, len(messages)):
                await pilot.pause(0.10)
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
        await pilot.resize_terminal(36, 14)
        await pilot.pause(0.10)
        checks["resize"] = bool(before) and before[0] in visible()
        await app._handle_client_event(ClientEvent("assistant_delta", text="最新片段"))
        await app._handle_client_event(ClientEvent("assistant_done"))
        await pilot.pause(0.10)
        checks["reading"] = bool(before) and before[0] in visible()
        await app._show_query("查询开头\n" + "内容\n" * 40)
        await pilot.pause(0.10)
        reply = list(transcript.query(MessageBlock))[-1]
        checks["query"] = reply.text.startswith("查询开头") and reply.region.y == transcript.content_region.y
        await pilot.press("alt+end")
        await pilot.pause(0.10)
        checks["return"] = transcript.is_vertical_scroll_end
        with TemporaryDirectory() as directory:
            export = app._export_transcript(str(Path(directory) / "history.md")).read_text(encoding="utf-8")
            copy = app._write_last_assistant_message(str(Path(directory) / "last.md")).read_text(encoding="utf-8")
        checks["export"] = all(text in export for text in messages) and "detail-marker" in export
        checks["copy"] = copy == "最新片段\n"
        transcript.scroll_home(animate=False)
        await app._clear_transcript()
        await app._add_message("清屏后\n" * 40, role="user")
        await pilot.pause(0.10)
        checks["reset"] = (
            transcript.is_vertical_scroll_end and len(app._transcript_records) == 1
            and [block.text for block in transcript.query(MessageBlock)] == ["清屏后\n" * 40]
        )
    return {
        "name": "textual_client_transcript_window",
        "passed": all(checks.values()),
        "detail": {"mounted": mounted, "checks": checks},
    }
