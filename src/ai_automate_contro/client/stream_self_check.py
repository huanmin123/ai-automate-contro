"""Streaming preview, full-source finalization, and bounded Markdown reuse."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from rich.markdown import Markdown
from textual.visual import RichVisual

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, MessageBlock


async def check_stream() -> dict[str, Any]:
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    checks: dict[str, bool] = {}
    async with app.run_test(size=(80, 24)) as pilot:
        def screen() -> str:
            return "\n".join(strip.text for strip in app.screen._compositor.render_strips())

        async def flush(chunk: str) -> MessageBlock:
            await app._handle_client_event(ClientEvent("assistant_delta", text=chunk))
            block = app.query_one(".assistant", MessageBlock)
            block.cancel_refresh()
            block._refresh_stream()
            await pilot.pause()
            return block

        chunks = ["**已完成**\n\n- 第一", "项\n- 第二项\n\n~~", "~python\nprint(1)\n\n", "print(2)\r\n~~", "~\r\n结尾"]
        await flush(chunks[0])
        checks["stable"] = "已完成" in screen() and "**已完成**" not in screen()
        await flush(chunks[1])
        checks["list"] = "第一项" in screen() and "第二项" in screen()
        await flush(chunks[2])
        checks["open_fence"] = "~~~python" in screen() and "print(1)" in screen()
        await pilot.resize_terminal(40, 20)
        await flush(chunks[3])
        checks["split_fence"] = "~~~python" in screen() and "print(2)" in screen()
        block = await flush(chunks[4])
        checks["closed_fence"] = "~~~" not in screen() and all(screen().count(s) == 1 for s in ("print(1)", "print(2)", "结尾"))
        await app._handle_client_event(ClientEvent("assistant_done"))
        await pilot.pause()
        source = "".join(chunks)
        checks["final"] = (
            isinstance(block.content, Markdown) and block.content.markup == source and not block.content.hyperlinks
            and app._transcript_records == [("assistant", source)]
        )
        await app._clear_transcript()
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        rendered = 0
        original = RichVisual.render_strips

        def measure(visual: RichVisual, *args: Any, **kwargs: Any) -> Any:
            nonlocal rendered
            if isinstance(visual._renderable, Markdown):
                rendered += len(visual._renderable.markup)
            return original(visual, *args, **kwargs)

        chunk = "**稳定段落** " + "中文说明与 CLI 兼容。" * 18 + "\n\n"
        frames = 12
        with patch.object(RichVisual, "render_strips", measure):
            for _ in range(frames):
                await flush(chunk)
        full_redraw = len(chunk) * frames * (frames + 1) // 2
        checks["incremental"] = 0 < rendered < full_redraw // 2
        await app._handle_client_event(ClientEvent("assistant_done"))
        await app._clear_transcript()
        cache = app._transcript.markdown
        for index in range(80):
            await app._add_message(f"历史 **{index}**", role="assistant")
        await pilot.pause(0.15)
        for _ in range(2):
            app._transcript.scroll_home(animate=False)
            await pilot.pause(0.15)
            app._transcript.scroll_end(animate=False)
            await pilot.pause(0.15)
        info = cache.cache_info()
        checks["bounded_reuse"] = info.hits > 0 and info.currsize == 64
        await app._clear_transcript()
        checks["released"] = cache.cache_info().currsize == 0
    return {
        "name": "textual_client_stream_preview",
        "passed": all(checks.values()),
        "detail": {"checks": checks, "rendered": rendered, "full_redraw": full_redraw, "cache_hits": info.hits},
    }
