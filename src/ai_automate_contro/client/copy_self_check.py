"""Exercise real mouse and Ctrl+C routing with Textual's in-process clipboard."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from rich.cells import cell_len
from textual.events import Paste
from textual.widgets import Input

from ai_automate_contro.client import windows_clipboard
from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, Composer, MessageBlock, ToolBlock


async def check_copy() -> dict[str, Any]:
    checks = {}
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    async with app.run_test(size=(48, 16)) as pilot:
        composer = app.query_one(Composer)
        composer.text = "草稿"
        composer.selection = type(composer.selection)((0, 0), (0, 1))
        original = composer.selection

        async def copy(block: MessageBlock, start: tuple[int, int], end: tuple[int, int]) -> str:
            await pilot.pause()
            await pilot.mouse_down(block, start)
            await pilot.hover(block, end)
            await pilot.mouse_up(block, end)
            await pilot.press("ctrl+c")
            return app.clipboard

        reply = await app._add_message("hello world **中文**", role="assistant")
        checks["partial"] = await copy(reply, (1, 0), (5, 0)) == "hello"
        checks["formatted"] = await copy(reply, (13, 0), (15, 0)) == "中文"
        checks["draft"] = composer.has_focus and composer.text == "草稿" and composer.selection == original
        await pilot.press("right", "shift+left", "ctrl+c")
        checks["composer"] = app.clipboard == "草" and not app.screen.selections
        await app._handle_client_event(ClientEvent("assistant_delta", text="**first**\n\nsecond"))
        await pilot.pause(0.12)
        stream = list(app.query(MessageBlock))[-1]
        checks["stream"] = await copy(stream, (1, 0), (3, 2)) == "first\n\nsec"
        await app._handle_client_event(ClientEvent("assistant_done"))
        await app._handle_client_event(ClientEvent("tool_finished", title="run_plan", text="abc", data={"ok": True}))
        tool = app.query_one(ToolBlock)
        checks["tool"] = (await copy(tool, (1, 0), (6, 0))).startswith("▸ 已") and not tool.expanded
        await pilot.click(tool)
        checks["click"] = tool.expanded and composer.has_focus

        composer.text = ""
        await pilot.press("你", "好", "shift+left", "shift+enter")
        checks["newline_selection"] = composer.text == "你\n" and composer.selection.is_empty
        await pilot.press("ctrl+z")
        checks["undo_newline"] = composer.text == "你好" and composer.selected_text == "好"

        # Exercise both input paths without accessing the developer's clipboard.
        with (
            patch.object(windows_clipboard, "enabled", return_value=True),
            patch.object(windows_clipboard, "sequence", return_value=1) as sequence,
            patch.object(windows_clipboard, "read_text", return_value="中文") as read,
            patch.object(windows_clipboard, "write_text") as write,
            patch.object(app.backend, "attach_clipboard_images", return_value=[]) as attach,
        ):
            composer.text = "草稿"
            composer.selection = type(composer.selection)((0, 0), (0, 1))
            await pilot.press("ctrl+c")
            checks["windows_copy"] = write.called and write.call_args.args == ("草",) and app.clipboard == "草"
            await pilot.press("ctrl+v")
            composer.post_message(Paste("中文"))
            await pilot.pause()
            checks["key_then_paste"] = composer.text == "中文稿"
            composer.post_message(Paste("中文"))
            await pilot.pause()
            await pilot.press("ctrl+v")
            checks["paste_then_key"] = composer.text == "中文中文稿"
            await pilot.press("ctrl+v", "ctrl+v")
            checks["repeat_key"] = composer.text == "中文" * 4 + "稿"
            composer.text = ""
            read.return_value = "内容\r\n" * 12
            await pilot.press("ctrl+v")
            checks["fold"] = bool(composer._folds) and composer.expanded_text == read.return_value
            await pilot.press("shift+left", "alt+enter")
            checks["newline_fold"] = composer.expanded_text == "\n" and composer.selection.is_empty
            await pilot.press("ctrl+z")
            checks["undo_newline_fold"] = bool(composer._folds) and composer.expanded_text == read.return_value
            checks["text_only"] = attach.await_count == 0
            read.return_value = None
            await pilot.press("ctrl+v")
            await app.workers.wait_for_complete()
            checks["image_fallback"] = attach.await_count == 1

            draft = composer.text
            read.return_value = "替换后的文本"
            sequence.side_effect = [1, 2]
            await pilot.press("ctrl+v")
            checks["changed_text"] = composer.text == draft
            # An empty paste also carries the original clipboard version.
            errors = len(app._transcript_records)
            sequence.side_effect = [2, 3]
            composer.post_message(Paste(""))
            await pilot.pause()
            await app.workers.wait_for_complete()
            checks["changed_before_read"] = attach.await_count == 1 and "重新粘贴" in app._transcript_records[-1][1]
            read.return_value = None
            attach.return_value = ["[图片 #1]"]
            sequence.side_effect = [3, 3, 3, 4]
            await pilot.press("ctrl+v")
            await app.workers.wait_for_complete()
            checks["changed_after_read"] = (
                attach.await_count == 2 and composer.text == draft
                and len(app._transcript_records) == errors + 2
                and "重新粘贴" in app._transcript_records[-1][1]
            )
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    async with app.run_test(size=(60, 20)) as pilot:
        composer = app.query_one(Composer)
        composer.text = "输入法候选框关联位置验证" * 2
        composer.move_cursor(composer.document.end)
        await pilot.resize_terminal(36, 18)
        await pilot.pause()
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        origin = composer.content_region.offset
        checks["ime_reflow"] = app.cursor_position == origin + (48, 0)
        await pilot.press("alt+enter")
        await pilot.pause()
        checks["ime_newline"] = app.cursor_position == composer.content_region.offset + (0, 1)
        await pilot.press("enter")
        await pilot.pause()
        checks["ime_sent"] = app.cursor_position == composer.content_region.offset and not composer.text
        await pilot.press("中", "文", "shift+left")
        selection = composer.selection
        await pilot.press("ctrl+f", "查", "找", "left")
        await pilot.resize_terminal(48, 18)
        await pilot.pause()
        field = app.screen.query_one(Input)
        checks["ime_modal"] = field.has_focus and app.cursor_position == field.content_region.offset + (2, 0)
        await pilot.resize_terminal(80, 24)
        field.value = "查询历史文档" * 4
        field.cursor_position = len(field.value)
        await pilot.pause()
        await pilot.resize_terminal(36, 18)
        await pilot.pause()

        def aligned() -> bool:
            x = field.content_region.x + cell_len(field.value[:field.cursor_position]) - field.scroll_offset.x
            return field.content_region.contains(x, field.content_region.y) and app.cursor_position == (x, field.content_region.y)

        checks["ime_long"] = aligned()
        for key in ("left", "home", "right", "end"):
            await pilot.press(key)
            await pilot.pause()
            checks[f"ime_long_{key}"] = aligned()
        await pilot.press("escape")
        await pilot.pause()
        checks["ime_resume"] = (
            composer.has_focus and composer.text == "中文" and composer.selection == selection
            and app.cursor_position == composer.content_region.offset + (2, 0)
        )
    return {"name": "textual_client_mouse_copy", "passed": all(checks.values()), "detail": checks}
