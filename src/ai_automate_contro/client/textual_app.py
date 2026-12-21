from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any
from unicodedata import east_asian_width

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.events import Click, Paste, Resize
from textual.message import Message
from textual.timer import Timer
from textual.widgets import Input, Static, TextArea

from ai_automate_contro.ai.work_plan import WORK_GOAL_STATUS_LABELS, format_work_goal
from ai_automate_contro.client import windows_clipboard
from ai_automate_contro.client.backend import AITerminalBackend, AgentClientBackend
from ai_automate_contro.client.backend import CONFIRM_CURRENT_WAIT, FEEDBACK_OR_CORRECTION
from ai_automate_contro.client.commands import (
    APPROVAL_COMMANDS,
    CONTEXTUAL_COMMANDS,
    ClientCommandSpec,
    client_command_suggestions,
    all_client_commands,
    is_verify_command,
)
from ai_automate_contro.client.approval_view import ApprovalDetails, ApprovalNotice
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.message_selection import SelectableMessage
from ai_automate_contro.client.folded_paste import PasteTextArea
from ai_automate_contro.client.path_completion import ImagePathPanel
from ai_automate_contro.client.presentation import compact_tool_line, read_file_summary, tool_action, welcome_text
from ai_automate_contro.client.image_preview import ImagePreview
from ai_automate_contro.client.input_history import PromptHistory
from ai_automate_contro.client.queue_panel import QueuedPrompt, QueuePanel
from ai_automate_contro.client.search_panel import MessageHit, SearchPanel
from ai_automate_contro.client.session_panel import SessionPanel
from ai_automate_contro.client.shortcuts import ShortcutPanel
from ai_automate_contro.client.stream_preview import StreamPreview, render_markdown
from ai_automate_contro.client.transcript import Transcript
from ai_automate_contro.app.errors import format_error_for_terminal


if TYPE_CHECKING:
    from ai_automate_contro.client.assistant_markdown import Markdown


MAX_TOOL_DETAIL_CHARS = 420
MAX_COMPACT_EVENT_CHARS = 120
COMPOSER_MIN_LINES = 1
COMPOSER_MAX_LINES = 8
COMMAND_PALETTE_VISIBLE_ROWS = 5
STREAM_REFRESH_SECONDS = 1 / 60
THINKING_IDLE_TICKS = 3
THINKING_TICK_SECONDS = 0.35
THINKING_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


@dataclass
class TurnSummary:
    message: str
    assistant_chars: int = 0
    verification_result: bool = False
    tools_started: list[str] = None  # type: ignore[assignment]
    tools_done: list[str] = None  # type: ignore[assignment]
    tools_failed: list[str] = None  # type: ignore[assignment]
    plan_events: list[str] = None  # type: ignore[assignment]
    files: list[str] = None  # type: ignore[assignment]
    diffs: list[str] = None  # type: ignore[assignment]
    artifacts: list[str] = None  # type: ignore[assignment]
    activities: list[str] = None  # type: ignore[assignment]
    approvals: list[str] = None  # type: ignore[assignment]
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.tools_started = []
        self.tools_done = []
        self.tools_failed = []
        self.plan_events = []
        self.files = []
        self.diffs = []
        self.artifacts = []
        self.activities = []
        self.approvals = []
        self.errors = []

    def has_visible_work(self) -> bool:
        return any(
            (
                self.tools_started,
                self.tools_done,
                self.tools_failed,
                self.plan_events,
                self.files,
                self.diffs,
                self.artifacts,
                self.activities,
                self.approvals,
                self.errors,
            )
        )


class Intervention(str):
    """One confirmed batch, separate from input received while stopping."""


@dataclass(frozen=True)
class InterruptTarget:
    turn_id: int | None
    task: asyncio.Task[None] | None
    count: int


class EscapeOperation(Enum):
    CANCEL_WAIT = "取消等待"
    REJECT = "拒绝"
    INTERVENE = "介入"
    INTERRUPT = "中断"
    DISMISS = "收起"


class MessageBlock(SelectableMessage):
    def __init__(
        self, text: str = "", *, role: str, streaming: bool = False,
        markdown: Callable[[str], Markdown] | None = None, **kwargs: Any,
    ) -> None:
        self._markdown = markdown
        self._preview: StreamPreview | None = None
        self.role = role
        self.text = text
        self.streaming = streaming
        self._pending_refresh: asyncio.TimerHandle | None = None
        super().__init__(self._renderable(), classes=f"message {role}", **kwargs)

    def append(self, text: str) -> None:
        # Keep raw text current for /export and /copy-last. Only defer rendering.
        self.text += text
        if self._pending_refresh is None:
            self._pending_refresh = asyncio.get_running_loop().call_later(
                STREAM_REFRESH_SECONDS, self._refresh_stream
            )

    def _refresh_stream(self) -> None:
        self._pending_refresh = None
        if self._preview is None:
            self._preview = StreamPreview(self)
        self._preview.advance(self.text)
        self.update(self._preview)

    def cancel_refresh(self) -> None:
        if self._pending_refresh is not None:
            self._pending_refresh.cancel()
            self._pending_refresh = None

    def on_unmount(self) -> None:
        self.cancel_refresh()

    def finalize(self) -> None:
        if not self.streaming:
            return
        self.cancel_refresh()
        self.streaming = False
        self._preview = None
        self.update(self._renderable())

    def snapshot(self) -> Callable[[], MessageBlock] | None:
        if self.streaming:
            return None
        block_type, text, role = type(self), self.text, self.role
        progress = self.has_class("work-progress")
        markdown = self._markdown

        def restore() -> MessageBlock:
            block = block_type(text, role=role, markdown=markdown)
            if progress:
                block.add_class("work-progress")
            return block

        return restore

    def _renderable(self) -> object:
        if self.role == "assistant" and self.text:
            if self.streaming:
                return Text(self.text)
            return (self._markdown or render_markdown)(self.text)
        if self.role in {"verification", "tool"}:
            return Text(self.text)
        if self.role == "user":
            if is_verify_command(self.text):
                return Text("› " + self.text)
            return Text(_prefix_lines(self.text, "› "))
        if self.role == "meta":
            return Text(_prefix_lines(self.text, "· "))
        if self.role == "plan":
            return _event_line(self.text, "· ")
        if self.role == "file":
            return _event_line(self.text, "· ")
        if self.role == "artifact":
            return _event_line(self.text, "↳ ")
        if self.role == "activity":
            return Text(_event_line(self.text, "· "))
        if self.role == "summary":
            return _prefix_lines(self.text, "· ")
        if self.role == "diff":
            return _render_diff_text(self.text)
        if self.role == "error":
            return _prefix_lines(self.text, "× ")
        if self.role == "approval":
            return Text(_prefix_lines(self.text, "◇ "))
        return self.text


@dataclass
class ToolCall:
    event: ClientEvent
    record_index: int
    # The first call owns the group override, including while its page is archived.
    expanded: bool | None = None
    full_detail: str | None = None
    preview: str | None = None

    def detail(self) -> str:
        if self.full_detail is None:
            self.full_detail = _format_tool_event(self.event, show_details=True)
        return self.full_detail

    def display_detail(self) -> str:
        if self.preview is None:
            full = self.detail()
            self.preview = _tool_preview(full) if _tool_phase(self.event) == "done" else full
        return self.preview

    def record(self, show_details: bool) -> str:
        return self.detail() if show_details else _format_tool_event(self.event, show_details=False)


def _tool_preview(text: str) -> str:
    # Limit both rows and characters, including single-line JSON string values.
    side_lines, side_chars = 200, 8000
    if len(text) <= 2 * side_chars and text.count("\n") < 2 * side_lines:
        return text
    head = "\n".join(text[:side_chars].split("\n", side_lines)[:side_lines])
    tail = "\n".join(text[-side_chars:].rsplit("\n", side_lines)[-side_lines:])
    return f"{head}\n… 已省略中间内容，用 /export 查看全文 …\n{tail}"


class ToolBlock(MessageBlock):
    """One visible run of adjacent calls. Each call keeps its own export position."""

    def __init__(self, calls: list[ToolCall], *, show_details: bool) -> None:
        self.calls = calls
        self.tool_name = _tool_event_name(calls[0].event)
        self.running = sum(_tool_phase(call.event) == "running" for call in calls)
        self.failures = [call for call in calls if _tool_phase(call.event) == "failed"]
        self.expanded = self._resolve_details(show_details)
        super().__init__(self._display_text(self.expanded), role="tool")
        self._sync_phase_class(self.expanded)

    def _resolve_details(self, default: bool) -> bool:
        override = self.calls[0].expanded
        return default if override is None else override

    def _renderable(self) -> Text:
        return Text(("▾ " if self.expanded else "▸ ") + self.text)

    def on_click(self, event: Click) -> None:
        if event.button != 1 or self.text_selection is not None:
            return
        event.stop()
        self.calls[0].expanded = not self.expanded
        self.redisplay(self.app._show_tool_details)
        self.app.query_one(Composer).focus()
        if self.expanded:
            self.call_after_refresh(self._keep_header_visible)

    def _keep_header_visible(self) -> None:
        transcript = self.app._transcript
        if self.is_attached and self.region.y < transcript.content_region.y:
            transcript.reveal_block(self)

    def snapshot(self) -> Callable[[], MessageBlock] | None:
        if self.running:
            return None
        calls, app = self.calls, self.app
        return lambda: ToolBlock(calls, show_details=app._show_tool_details)

    def add_call(self, call: ToolCall, *, show_details: bool) -> None:
        self.calls.append(call)
        self.running += int(_tool_phase(call.event) == "running")
        if _tool_phase(call.event) == "failed":
            self.failures.append(call)
        self.redisplay(show_details)

    def finish(self, call: ToolCall, event: ClientEvent, *, show_details: bool) -> None:
        call.event = event
        call.full_detail = call.preview = None
        self.running -= 1
        if _tool_phase(event) == "failed":
            self.failures.append(call)
        self.redisplay(show_details)

    def _display_text(self, show_details: bool) -> str:
        if show_details:
            return "\n\n".join(call.display_detail() for call in self.calls)
        latest = (self.failures or self.calls)[-1].event
        summary = _tool_summary(latest)
        read_summary = None
        if self.failures:
            # A long output path in the event summary can hide the actual error.
            result = latest.data.get("result")
            if isinstance(result, dict) and result.get("error"):
                summary = str(result["error"])
        elif self.tool_name == "read_project_file_slice":
            # The backend summary may already have clipped the filename.
            read_summary = read_file_summary(latest.data, running=latest.kind == "tool_started")
        return compact_tool_line(
            self.tool_name, _single_line_preview(read_summary or summary, limit=MAX_COMPACT_EVENT_CHARS),
            formatted=read_summary is not None,
            count=len(self.calls), running=self.running, failed=len(self.failures),
        )

    def redisplay(self, show_details: bool) -> None:
        self.expanded = self._resolve_details(show_details)
        self.text = self._display_text(self.expanded)
        self.update(self._renderable())
        self._sync_phase_class(self.expanded)

    def _sync_phase_class(self, show_details: bool) -> None:
        self.tooltip = "点击收起本组" if show_details else "点击展开本组"
        self.set_class(show_details, "tool-details")
        self.set_class(bool(self.running and not self.failures), "tool-running")
        self.set_class(not self.running and not self.failures, "tool-done")
        self.set_class(bool(self.failures), "tool-failed")


class MetaBlock(MessageBlock):
    pass


class PlanProgressBlock(MessageBlock):
    pass


class FileChangeBlock(MessageBlock):
    pass


class DiffBlock(MessageBlock):
    pass


class ArtifactBlock(MessageBlock):
    pass


class ActivityBlock(MessageBlock):
    pass


class TurnSummaryBlock(MessageBlock):
    pass


class ApprovalBlock(MessageBlock):
    pass


class PromptMarker(Static):
    pass


APPROVAL_CHOICES = [
    ClientCommandSpec("reject", "拒绝整批请求，可填写原因", "approval"),
    ClientCommandSpec("approve", "批准整批请求", "approval"),
]


class CommandPalette(Static):
    def __init__(self) -> None:
        self.commands: list[ClientCommandSpec] = []
        self.selected_index = 0
        self.palette_offset = 0
        self.visible_rows = COMMAND_PALETTE_VISIBLE_ROWS
        super().__init__("", id="command_palette")
        self.display = False

    def show_commands(self, commands: list[ClientCommandSpec], *, selected_index: int = 0) -> None:
        self.commands = commands
        self.selected_index = _clamp_index(selected_index, len(commands))
        self._sync_scroll_offset()
        if not commands:
            self.hide()
            return
        self.display = True
        self.update(Text(self._render_text()))

    def hide(self) -> None:
        self.commands = []
        self.selected_index = 0
        self.palette_offset = 0
        self.display = False
        self.update("")

    def move_selection(self, delta: int) -> None:
        if not self.commands:
            return
        self.selected_index = (self.selected_index + delta) % len(self.commands)
        self._sync_scroll_offset()
        self.update(Text(self._render_text()))

    def selected_command(self) -> ClientCommandSpec | None:
        if not self.commands:
            return None
        return self.commands[_clamp_index(self.selected_index, len(self.commands))]

    def _render_text(self) -> str:
        lines = []
        visible_commands = self.visible_commands()
        for offset, command in enumerate(visible_commands):
            index = self.palette_offset + offset
            marker = "›" if index == self.selected_index else " "
            lines.append(f"{marker} /{command.name:<10} {command.description}")
        return "\n".join(lines)

    def set_visible_rows(self, rows: int) -> None:
        if self.visible_rows == rows:
            return
        self.visible_rows = rows
        if self.commands:
            self._sync_scroll_offset()
            self.update(Text(self._render_text()))

    def visible_commands(self) -> list[ClientCommandSpec]:
        end = self.palette_offset + self.visible_rows
        return self.commands[self.palette_offset : end]

    def _sync_scroll_offset(self) -> None:
        command_count = len(self.commands)
        if command_count <= self.visible_rows:
            self.palette_offset = 0
            return
        if self.selected_index < self.palette_offset:
            self.palette_offset = self.selected_index
        elif self.selected_index >= self.palette_offset + self.visible_rows:
            self.palette_offset = self.selected_index - self.visible_rows + 1
        max_offset = max(0, command_count - self.visible_rows)
        self.palette_offset = min(max(self.palette_offset, 0), max_offset)


class WorkPlan:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []
        self.summary = ""
        self.goal: dict[str, Any] | None = None

    def update_plan(self, items: Any, *, summary: Any = "", goal: dict[str, Any] | None = None) -> None:
        self.items = _normalize_work_plan_items_for_ui(items)
        self.summary = str(summary or "")
        self.goal = goal if self.items else None

    def progress(self) -> str:
        if not self.items:
            return "工作计划已清空"
        completed = sum(item["status"] == "completed" for item in self.items)
        active = next((item["title"] for item in self.items if item["status"] == "in_progress"), "")
        label = f"计划 {completed}/{len(self.items)}"
        if self.goal:
            status = WORK_GOAL_STATUS_LABELS[self.goal["status"]]
            label += f" · 目标{status}"
        return f"{label} · {active}" if active else label

    def render_text(self, *, compact: bool = False) -> str:
        if not self.items:
            return "当前没有工作计划。"
        total = len(self.items)
        completed = sum(item["status"] == "completed" for item in self.items)
        lines = [f"计划 {completed}/{total}"]
        if self.summary:
            summary = _single_line_preview(self.summary, limit=120) if compact else self.summary
            lines[0] += f" · {summary}"
        if self.goal and not compact:
            lines.append(format_work_goal(self.goal))
        visible_items = _visible_work_plan_items(self.items) if compact else self.items
        for item in visible_items:
            status = item.get("status") or "pending"
            marker = {
                "completed": "✓",
                "in_progress": "●",
                "pending": "○",
            }.get(status, "○")
            title = item.get("title") or ""
            if compact:
                title = _single_line_preview(title, limit=96)
            line = f"{marker} {title}"
            if item.get("note"):
                note = _single_line_preview(item["note"], limit=120) if compact else item["note"]
                line += f" · {note}"
            lines.append(line)
        hidden_completed = max(0, completed - sum(1 for item in visible_items if item.get("status") == "completed"))
        if hidden_completed:
            lines.append(f"✓ 已完成 {hidden_completed} 项")
        return "\n".join(lines)


class PendingQueuePanel(Static):
    def __init__(self) -> None:
        self.messages: list[str] = []
        super().__init__("", id="pending_queue_panel")
        self.display = False

    def update_queue(self, messages: list[str]) -> None:
        self.messages = [message for message in messages if message.strip()]
        if not self.messages:
            self.display = False
            self.update("")
            return
        self.display = True
        self.update(Text(self._render_text()))

    def _render_text(self) -> str:
        preview = " · ".join(_single_line_preview(text, limit=48) for text in self.messages[:2])
        return f"待处理 {len(self.messages)} 条 · F4  {preview}"

    def on_click(self, event: Click) -> None:
        if event.button == 1:
            event.stop()
            self.app.action_show_queue()


class Composer(PasteTextArea):
    BINDINGS = [
        Binding("ctrl+home", "draft_start", "草稿开头", show=False),
        Binding("ctrl+end", "draft_end", "草稿末尾", show=False),
        Binding("f2", "expand_pastes", "展开粘贴", show=False),
        Binding("ctrl+f", "find_message", "搜索对话", show=False),
        Binding("ctrl+r", "history_search", "搜索输入", show=False),
        Binding("enter", "submit", "发送", show=False),
        Binding("up", "cursor_up", "上一项", show=False),
        Binding("down", "cursor_down", "下一项", show=False),
    ]

    @dataclass
    class Submitted(Message):
        composer: "Composer"
        value: str

        @property
        def control(self) -> "Composer":
            return self.composer

    @dataclass
    class PaletteRequested(Message):
        composer: "Composer"
        action: str
        clipboard_sequence: int | None = None

        @property
        def control(self) -> "Composer":
            return self.composer

    _last_paste: tuple[bool, float, int, tuple[int, int]] | None = None

    def on_blur(self) -> None:
        self._last_paste = None
        self.app._invalidate_image_paste()

    def action_copy(self) -> None:
        if any(isinstance(widget, MessageBlock) for widget in self.screen.selections):
            self.screen.action_copy_text()
        else:
            super().action_copy()

    def action_draft_start(self) -> None:
        self.move_cursor((0, 0))

    def action_draft_end(self) -> None:
        self.move_cursor(self.document.end)

    def complete_image_path(self) -> bool:
        draft = self.text
        command, space, value = draft.partition(" ")
        if not space or command.lower() != "/image" or "\n" in value or self._folds:
            return False
        if not self.selection.is_empty or self.cursor_location != self.document.end:
            return False
        thread = self.app._work_plan_thread_id

        def accept(path: str | None) -> None:
            if path is not None and self.text == draft and self.app._work_plan_thread_id == thread:
                self.replace(path, (0, len(command) + 1), self.document.end, maintain_selection_offset=False)

        self.app.push_screen(ImagePathPanel(self.app.project_root, value), accept)
        return True

    def action_find_message(self) -> None:
        self.app._open_message_search()

    def action_history_search(self) -> None:
        self.app._open_search(history=True)

    def action_submit(self) -> None:
        text = self.expanded_text
        if self._folds and _is_command_input(text):
            # A later edit may have turned a folded prompt into a command.
            self.action_expand_pastes()
            return
        self.post_message(self.Submitted(self, text).set_sender(self))

    def action_newline(self) -> None:
        self.replace("\n", *self.selection, maintain_selection_offset=False)

    async def action_paste(self) -> None:
        self._log_input_debug("action_paste", before_text=self.text)
        sequence = None
        if windows_clipboard.enabled(self.app):
            sequence = windows_clipboard.sequence()
            draft, selection = self.text, self.selection
            try:
                text = await asyncio.to_thread(windows_clipboard.read_text)
                windows_clipboard.check_sequence(sequence)
            except (OSError, RuntimeError) as error:
                self.app.notify(str(error), title="读取剪贴板失败", severity="error")
                return
            if not self.has_focus or self.text != draft or self.selection != selection:
                return
            if text is not None:
                if text:
                    await self._insert_paste(Paste(text), from_key=True)
                return
        self.post_message(self.PaletteRequested(self, "paste", sequence).set_sender(self))

    def on_resize(self, _: Resize) -> None:
        # TextArea rewraps during Resize, after the app's resize handler.
        self.call_after_refresh(self.app._sync_composer_height)

    def action_cursor_up(self, select: bool = False) -> None:
        if select or not self._navigate(-1):
            super().action_cursor_up(select=select)

    def action_cursor_down(self, select: bool = False) -> None:
        if select or not self._navigate(1):
            super().action_cursor_down(select=select)

    def _navigate(self, direction: int) -> bool:
        palette = self.app.query_one(CommandPalette)
        if palette.display:
            palette.move_selection(direction)
            return True
        if not self.selection.is_empty or _is_command_input(self.text) or self.app._backend_status.get("pending_approval"):
            return False
        row = self.wrapped_document.location_to_offset(self.cursor_location).y
        boundary = 0 if direction < 0 else self.wrapped_document.height - 1
        if row != boundary:
            return False
        recalled = self.app._prompt_history.navigate(direction, self.expanded_text, self.expanded_cursor())
        if recalled is None:
            return False
        text, cursor = recalled
        self.load_text(text)
        self.move_cursor(cursor)
        return True

    async def _on_key(self, event: Any) -> None:
        if event.key != "ctrl+v":
            self._last_paste = None
        self._log_input_debug("key", event=event, before_text=self.text)
        if event.key in ("pageup", "pagedown"):
            event.stop()
            event.prevent_default()
            self.app._transcript.turn_page(event.key == "pagedown")
            return
        if _is_newline_key_event(event):
            event.stop()
            event.prevent_default()
            self.action_newline()
            self._log_input_debug("key_handled_newline", event=event, after_text=self.text)
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            if self._consume_line_continuation():
                self.action_newline()
                self._log_input_debug("key_handled_line_continuation", event=event, after_text=self.text)
                return
            self.action_submit()
            self._log_input_debug("key_handled_submit", event=event, after_text=self.text)
            return
        if event.key == "tab":
            event.stop()
            event.prevent_default()
            self.post_message(self.PaletteRequested(self, "complete").set_sender(self))
            self._log_input_debug("key_handled_palette_complete", event=event, after_text=self.text)
            return
        direction = _palette_move_direction(event)
        if direction is not None:
            event.stop()
            event.prevent_default()
            if direction == "up":
                self.action_cursor_up()
            else:
                self.action_cursor_down()
            return
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            self.post_message(self.PaletteRequested(self, "escape").set_sender(self))
            self._log_input_debug("key_handled_escape", event=event, after_text=self.text)
            return
        await super()._on_key(event)
        self._log_input_debug("key_after_super", event=event, after_text=self.text)

    async def _on_paste(self, event: Paste) -> None:
        self._log_input_debug("paste", event=event, paste_text=event.text, before_text=self.text)
        event.stop()
        event.prevent_default()
        if event.text:
            await self._insert_paste(event, from_key=False)
            self._log_input_debug("paste_after_super", event=event, paste_text=event.text, after_text=self.text)
            return
        sequence = windows_clipboard.sequence() if windows_clipboard.enabled(self.app) else None
        self.post_message(self.PaletteRequested(self, "paste", sequence).set_sender(self))
        self._log_input_debug("paste_empty_requested_clipboard", event=event, after_text=self.text)

    async def _insert_paste(self, event: Paste, *, from_key: bool) -> None:
        # Some terminals report one gesture as both Ctrl+V and bracketed paste.
        # Pair only opposite sources, once, without retaining the pasted text.
        local = windows_clipboard.enabled(self.app)
        if local:
            fingerprint = hash(event.text.replace("\r\n", "\n").replace("\r", "\n"))
            previous, self._last_paste = self._last_paste, None
            if previous is not None:
                key, when, content, cursor = previous
                if (
                    key != from_key and monotonic() - when < 0.2 and content == fingerprint
                    and self.selection.is_empty and self.cursor_location == cursor
                ):
                    return
        if not self.fold_paste(event.text):
            await super()._on_paste(event)
        if local:
            self._last_paste = from_key, monotonic(), fingerprint, self.cursor_location

    def _consume_line_continuation(self) -> bool:
        text = self.expanded_text
        stripped = text.rstrip(" \t")
        if not stripped.endswith("\\") or stripped.endswith("\\\\"):
            return False
        self.load_text(stripped[:-1])
        _move_composer_cursor_to_end(self)
        return True

    def _log_input_debug(
        self,
        phase: str,
        *,
        event: Any | None = None,
        paste_text: str | None = None,
        before_text: str | None = None,
        after_text: str | None = None,
    ) -> None:
        app = getattr(self, "app", None)
        logger = getattr(app, "_log_composer_input_debug", None)
        if not callable(logger):
            return
        logger(
            phase,
            event=_event_debug_payload(event),
            paste_text=_text_debug_payload(paste_text),
            before_text=_text_debug_payload(before_text),
            after_text=_text_debug_payload(after_text),
            cursor_location=getattr(self, "cursor_location", None),
            selection_start=getattr(self.selection, "start", None),
            selection_end=getattr(self.selection, "end", None),
        )


class AICTextualApp(App[None]):
    CSS = """
    Screen {
        background: #101214;
        color: #e7e2d8;
    }

    #root {
        height: 100%;
        background: #101214;
    }

    #transcript {
        height: 1fr;
        padding: 1 0 0 0;
        background: #101214;
    }

    #welcome {
        height: auto;
        margin: 0 2 1 2;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    #input_panel {
        height: auto;
        padding: 0 0 1 0;
        background: #101214;
    }

    #input_panel.short {
        padding: 0;
    }

    #input_panel.short #composer_row {
        min-height: 1;
        padding: 0 1;
    }

    #command_palette {
        text-wrap: nowrap;
        text-overflow: ellipsis;
        padding: 0 1;
        color: #a7afba;
        background: #1a1d20;
    }

    #pending_queue_panel, .work-progress, #status {
        height: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    #pending_queue_panel {
        padding: 0 1;
        color: #c8d0dc;
    }

    #composer_row {
        height: auto;
        min-height: 3;
        background: #2d3035;
        padding: 1;
    }

    #prompt_marker {
        width: 3;
        min-height: 1;
        color: #ffd166;
        background: #2d3035;
        padding: 0 0;
        text-style: bold;
    }

    #composer {
        height: 1;
        min-height: 1;
        max-height: 8;
        width: 1fr;
        margin: 0 0;
        padding: 0 0;
        border: none;
        background: #2d3035;
        color: #fff7e8;
        scrollbar-size: 0 0;
    }

    #composer:focus {
        border: none;
        background: #2d3035;
    }

    #composer .text-area--cursor-line {
        background: #33373d;
    }

    #composer .text-area--cursor {
        color: #101214;
        background: #ffd166;
        text-style: reverse bold;
    }

    #composer .text-area--selection {
        background: #56606b;
        color: #fffaf0;
    }

    #composer .text-area--placeholder {
        color: #a7afba;
        text-style: none;
    }

    #status {
        padding: 0 1;
        color: #a7afba;
        background: #101214;
    }

    #status.waiting {
        color: #e8c77a;
    }

    #status.working {
        color: #9ccfd8;
    }

    .message {
        width: 100%;
        margin: 0 0 1 0;
        padding: 0 0;
    }

    .user {
        background: #21252a;
        color: #f3efe7;
        min-height: 1;
        padding: 0 1;
    }

    .assistant {
        background: #101214;
        color: #f3efe7;
        margin: 1 0;
        padding: 0 1;
    }

    .tool {
        color: #a7afba;
        background: #101214;
        height: 1;
        min-height: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
        margin: 0 0;
        padding: 0 0 0 1;
    }

    .tool-details {
        height: auto;
        text-wrap: wrap;
        margin: 0 0 1 0;
        padding: 1 1;
        background: #16191c;
    }

    .tool:hover {
        background: #21252a;
    }

    .tool-running {
        color: #9ccfd8;
    }

    .tool-done {
        color: #a7afba;
    }

    .tool-failed {
        color: #ffb4ab;
        background: #101214;
    }

    .meta, .summary, .plan, .file, .artifact, .activity {
        color: #a7afba;
        padding: 0 1;
    }

    .plan, .file, .artifact, .activity {
        height: auto;
        min-height: 1;
        margin: 0;
    }

    .file, .artifact {
        color: #9ccfd8;
    }

    .diff {
        color: #d6d0c4;
        background: #121416;
        padding: 1 1;
        border-left: tall #7a6f55;
    }

    .approval {
        color: #e8c77a;
        background: #211f19;
        padding: 0 1;
        border-left: tall #e8c77a;
    }

    .error {
        color: #ffb4ab;
        background: #2b1718;
        padding: 0 1;
        border-left: tall #ff6b6b;
    }

    """

    BINDINGS = [
        ("ctrl+c", "quit", "退出"),
        ("ctrl+q", "quit", "退出"),
        ("alt+end", "follow_output", "回到最新"),
        ("f1", "show_shortcuts", "快捷键"),
        ("f3", "preview_images", "预览图片"),
        ("f4", "show_queue", "待处理消息"),
        ("ctrl+g", "approval_details", "确认详情"),
    ]

    def __init__(
        self,
        backend: AgentClientBackend,
        *,
        project_root: Path | None = None,
        title: str = "ai-automate-contro",
    ) -> None:
        super().__init__()
        self.backend = backend
        self._transcript = Transcript(id="transcript")
        self.project_root = project_root.resolve() if project_root is not None else Path.cwd().resolve()
        self.title = title
        self._queue: deque[str] = deque()
        self._prompt_history = PromptHistory()
        self._image_paste_revision = 0
        self._client_closing = False
        self._busy = False
        self._drain_scheduled = False
        self._current_assistant: MessageBlock | None = None
        self._current_assistant_record_index: int | None = None
        self._transcript_lock = asyncio.Lock()
        self._active_tools: dict[str, deque[tuple[ToolBlock, ToolCall]]] = {}
        self._last_tool: ToolBlock | None = None
        self._last_progress: MessageBlock | None = None
        self._tool_calls: list[ToolCall] = []
        self._show_tool_details = False
        self._message_locations: list[tuple[int, int]] = []
        self._transcript_records: list[tuple[str, str]] = []
        self._status_message = "就绪"
        self._approval_draft = False
        self._approval_expired = False
        self._escape_decision: EscapeOperation | None = None
        self._backend_status: dict[str, Any] = {}
        self._status_revision = 0
        self._approval_notice = ApprovalNotice()
        self._work_plan = WorkPlan()
        self._work_plan_thread_id = ""
        self._thinking = False
        self._welcome = Static("", id="welcome")
        self._welcome.display = False
        self._turn_started_at: float | None = None
        self._thinking_tick = 0
        self._assistant_idle_ticks = 0
        self._thinking_timer: Timer | None = None
        self._active_turn_id: int | None = None
        self._active_turn_task: asyncio.Task[None] | None = None
        self._interrupt_done = asyncio.Event()
        self._interrupt_done.set()
        self._turn_sequence = 0
        self._wait_sequence = 0
        self._answered_wait: int | None = None
        self._suppressed_turn_ids: set[int] = set()
        self._active_summary: TurnSummary | None = None
        self._pre_echoed_queue_messages: deque[str] = deque()
        self._first_draft = True
        self._input_debug_enabled = os.environ.get("AIC_TEXTUAL_INPUT_DEBUG", "0").lower() not in {
            "0",
            "false",
            "no",
        }
        self._input_debug_path = self.project_root / ".keygen" / "textual-input-debug.jsonl"

    def compose(self) -> ComposeResult:
        with Vertical(id="root"):
            yield self._transcript
            yield self._transcript.latest
            yield self._welcome
            with Vertical(id="input_panel"):
                yield self._approval_notice
                yield CommandPalette()
                yield PendingQueuePanel()
                with Horizontal(id="composer_row"):
                    yield PromptMarker("›", id="prompt_marker")
                    yield Composer(
                        "",
                        soft_wrap=True,
                        tab_behavior="focus",
                        show_line_numbers=False,
                        highlight_cursor_line=False,
                        compact=True,
                        id="composer",
                    )
                yield Static("", id="status")

    def on_mount(self) -> None:
        self.screen_change_signal.subscribe(self, self._screen_changed, immediate=True)
        self._transcript.anchor()
        self.query_one("#composer", Composer).focus()
        self._sync_composer_height()
        self._set_status("就绪")
        self._thinking_timer = self.set_interval(
            THINKING_TICK_SECONDS,
            self._tick_thinking_indicator,
            name="thinking-indicator",
            pause=True,
        )
        self.run_worker(self._refresh_backend_status(), name="initial-status", exclusive=False)

    def _screen_changed(self, _: Any) -> None:
        self._invalidate_image_paste()
        self.call_after_refresh(self._sync_input_cursor)

    def _sync_input_cursor(self) -> None:
        # A resize rewraps TextArea without moving its selection. The terminal
        # still uses the previous cursor coordinates for the IME until repainted.
        field = self.screen.focused
        if not isinstance(field, (TextArea, Input)) or not field.is_attached:
            return
        if isinstance(field, TextArea):
            field.scroll_cursor_visible(animate=False)
        position = field.cursor_screen_offset
        if self.cursor_position != position:
            self.cursor_position = position
            field.refresh()

    def on_text_selected(self) -> None:
        if self.screen is self.default_screen and any(isinstance(w, MessageBlock) for w in self.screen.selections):
            self.screen.set_focus(self.query_one(Composer), scroll_visible=False)

    def _invalidate_image_paste(self) -> None:
        self._image_paste_revision += 1

    def on_text_area_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        if isinstance(event.text_area, Composer):
            self._invalidate_image_paste()
            if self.screen is self.default_screen and self.screen.selections:
                self.screen.clear_selection()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id == "composer":
            if self._first_draft and not self._client_closing and isinstance(self.backend, AITerminalBackend):
                draft = event.text_area.text.lstrip()
                if draft and not draft.startswith("/"):
                    self._first_draft = False
                    self.backend.prepare_first_request()
            self._invalidate_image_paste()
            self._sync_command_palette()
            self._sync_composer_height()
            self._sync_welcome()
            if self._backend_status.get("pending_attachments"):
                self._render_status()

    def on_resize(self, _: Resize) -> None:
        self.call_after_refresh(self._sync_composer_height)
        self.call_after_refresh(self._sync_welcome)
        self.call_after_refresh(self._render_status)

    async def on_key(self, event: Any) -> None:
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            self._handle_escape_key()

    async def on_composer_submitted(self, event: Composer.Submitted) -> None:
        if self._client_closing:
            return
        text = event.value
        command_text = text.strip()
        if self._handle_palette_submit_completion(command_text):
            return
        if self._wait_answered() and not _is_command_input(text):
            self._set_status("已收到输入，等待更新，草稿未发送")
            return
        approval = _is_approval_command(command_text)
        if approval:
            # A repeated key can leave an old Submitted event behind a clear.
            if text != event.composer.text:
                return
            if self._approval_draft and (self._approval_expired or not self._can_choose_approval()):
                self._approval_expired = True
                self._render_status()
                return
        self._approval_draft = False
        self._approval_expired = False
        self._prompt_history.reset_navigation()
        if approval:
            # Undo must never replay a decision against a later request.
            event.composer.load_text("")
        else:
            event.composer.clear()
        self._sync_composer_height()
        self._hide_command_palette()
        if not text.strip():
            return
        if is_verify_command(text) and (self._busy or self._drain_scheduled or self._has_active_wait()):
            if text == "/verify cancel":
                await self._add_message(text, role="user")
                await self._submit_during_active_turn(text)
            else:
                await self._add_message("当前轮次未结束，验收命令未排队。取消验收请单独发送 /verify cancel", role="error")
            return
        if await self._handle_local_command(command_text):
            return
        if self._interrupting and self._has_active_wait() and not _is_command_input(text):
            self._enqueue_user_message(Intervention(text))
            return
        if self._has_active_wait():
            wait = self._wait_identity()
            context = self._active_turn_input_context()
            await self._add_message(text, role="user")
            if wait == self._wait_identity() and not self._interrupting:
                self._set_status("已收到输入，正在判断")
            self.run_worker(
                self._route_active_turn_input(text, wait, context),
                name="active-turn-input", group="active-turn-input", exclusive=False,
            )
            return
        if self._busy and _is_busy_direct_command(text):
            await self._add_message(text, role="user")
            await self._submit_during_active_turn(text)
            return
        if not self._backend_status.get("pending_approval") and not self._backend_status.get("pending_attachments"):
            self._prompt_history.remember(text)
            if QueuedPrompt.accepts(text) and not self._image_command_pending():
                text = QueuedPrompt(text)
        self._enqueue_user_message(text)
        self._schedule_queue_drain()

    def copy_to_clipboard(self, text: str) -> None:
        if not windows_clipboard.enabled(self):
            return super().copy_to_clipboard(text)
        try:
            windows_clipboard.write_text(text)
        except (OSError, RuntimeError) as error:
            self.notify(str(error), title="复制失败", severity="error")
            return
        self._clipboard = text

    def on_composer_palette_requested(self, event: Composer.PaletteRequested) -> None:
        event.stop()
        self._log_composer_input_debug(
            "palette_requested",
            action=event.action,
            composer_text=_text_debug_payload(event.composer.text),
        )
        if event.action == "escape":
            self._handle_escape_key()
            return
        if event.action == "hide":
            self._hide_command_palette()
            return
        if event.action == "paste":
            self.run_worker(
                self._paste_from_clipboard(event.composer, event.clipboard_sequence), name="composer-paste",
            )
            return
        palette = self._palette()
        if event.action == "complete":
            if not event.composer.text and self._can_choose_approval():
                if palette.commands == APPROVAL_CHOICES:
                    palette.move_selection(1)
                else:
                    palette.show_commands(APPROVAL_CHOICES)
                    self._sync_composer_height()
                    self._render_status()
                return
            if not palette.display and event.composer.complete_image_path():
                return
            if not palette.commands:
                self._sync_command_palette()
            selected = palette.selected_command()
            if selected is not None and palette.commands != APPROVAL_CHOICES:
                self._fill_command(selected)

    def _handle_escape_key(self) -> None:
        if self._palette().display:
            self._hide_command_palette()
            return
        self._cancel_or_interrupt()

    @property
    def _interrupting(self) -> bool:
        return not self._interrupt_done.is_set()

    def _claim_interrupt(self) -> InterruptTarget:
        self._wait_sequence += 1
        self._interrupt_done.clear()
        return InterruptTarget(self._active_turn_id, self._active_turn_task, len(self._queue))

    def _wait_answered(self) -> bool:
        return self._has_active_wait() and self._answered_wait == self._wait_sequence

    def _claim_wait_reply(self) -> int:
        # Invalidate classifications already in flight and reserve this prompt
        # until a new request arrives, even if it has exactly the same wording.
        self._wait_sequence += 1
        self._answered_wait = self._wait_sequence
        return self._wait_sequence

    def _escape_operation(self) -> EscapeOperation | None:
        """Use one priority order for the footer and the actual Esc dispatch."""
        if self._escape_decision is not None or self._interrupting or self._wait_answered():
            return None
        if self._has_active_wait() and not self._queue:
            return EscapeOperation.CANCEL_WAIT
        if not self._busy:
            return EscapeOperation.REJECT if self._is_tool_approval_pending() else None
        return EscapeOperation.INTERVENE if self._queue else EscapeOperation.INTERRUPT

    def _cancel_or_interrupt(self) -> None:
        if self._escape_decision is not None:
            return
        operation = self._escape_operation()
        # Claim the decision before scheduling. Two keys can arrive in one frame.
        if operation in (EscapeOperation.CANCEL_WAIT, EscapeOperation.REJECT):
            self._escape_decision = operation
        if operation is EscapeOperation.CANCEL_WAIT:
            generation = self._claim_wait_reply()
            self.run_worker(self._cancel_active_wait_from_escape(generation), name="escape-cancel-active-wait", exclusive=False)
        elif operation is EscapeOperation.REJECT:
            self.run_worker(self._reject_pending_approval_from_escape(), name="escape-reject-pending-approval", exclusive=False)
        elif operation:
            target = self._claim_interrupt()
            self.run_worker(self._interrupt_active_turn(target), name="interrupt-active-turn", exclusive=False)
        elif self._interrupting:
            self._set_status("正在中断")
        elif self._backend_status.get("pending_approval"):
            self._set_status("等待人工确认：请输入继续或停止")
        else:
            self._hide_command_palette()

    def _wait_identity(self) -> tuple[Any, ...]:
        return (
            self._work_plan_thread_id, self._active_turn_id, self._wait_sequence,
            self._interrupting, self._approval_notice.wait_key,
        )

    async def _route_active_turn_input(
        self, text: str, wait: tuple[Any, ...], context: dict[str, Any],
    ) -> None:
        try:
            intent = await self.backend.classify_active_turn_input(text, context=context)
        except Exception as error:
            await self._add_message(_format_error_text(str(error)), role="error")
            intent = FEEDBACK_OR_CORRECTION
        if self._client_closing:
            return
        # Never let a late classification confirm or interrupt a different wait.
        if self._interrupting or self._wait_answered() or wait != self._wait_identity() or not self._has_active_wait():
            if intent == CONFIRM_CURRENT_WAIT or wait[0] != self._work_plan_thread_id:
                await self._add_message("原等待已变化，这条输入未发送。", role="error")
            else:
                self._pre_echoed_queue_messages.append(text)
                self._enqueue_user_message(Intervention(text))
                self._schedule_queue_drain()
            return
        if intent == CONFIRM_CURRENT_WAIT:
            generation = self._claim_wait_reply()
            self._set_status("已收到输入，正在继续")
            await self._confirm_active_wait(text, generation)
            return
        self._set_status("已收到反馈，正在介入")
        await self._intervene_with_pre_echoed_input(text)

    async def _submit_during_active_turn(self, text: str) -> None:
        try:
            handled = await self.backend.submit_during_turn(text)
        except Exception as error:
            await self._add_message(_format_error_text(str(error)), role="error")
            self._set_status("输入处理失败")
            return
        if not handled:
            await self._add_message("当前等待没有接收这条输入，请重新发送或按 Esc 介入。", role="error")
            self._set_status("输入未被接收")

    async def _reject_pending_approval_from_escape(self) -> None:
        command = "/reject 用户按 Esc 取消当前等待。"
        self._pre_echoed_queue_messages.append(command)
        self._queue.appendleft(command)
        self._sync_queue_panel()
        await self._add_message("Esc 已请求取消整批工具调用。", role="meta")
        self._set_status("正在拒绝审批")
        self._schedule_queue_drain()

    async def _cancel_active_wait_from_escape(self, generation: int) -> None:
        try:
            await self._add_message("Esc 已请求停止当前等待。", role="meta")
            if generation == self._wait_sequence:
                self._set_status("正在停止等待")
                await self._confirm_active_wait("停止", generation, stopping=True)
        finally:
            self._escape_decision = None
            self._render_status()

    async def _confirm_active_wait(self, text: str, generation: int, *, stopping: bool = False) -> None:
        failure = ""
        try:
            async for event in self.backend.confirm_active_wait(text):
                if event.kind == "error":
                    failure = "输入未被接收"
                await self._handle_client_event(event)
        except Exception as error:
            await self._add_message(_format_error_text(str(error)), role="error")
            failure = "输入处理失败"
        if generation != self._wait_sequence:
            return
        if failure:
            self._answered_wait = None
            self._set_status("停止等待失败" if stopping else failure)
            return
        await self._refresh_backend_status()

    async def _intervene_with_pre_echoed_input(self, text: str) -> None:
        if self._client_closing:
            return
        if self._interrupting:
            self._pre_echoed_queue_messages.append(text)
            self._enqueue_user_message(text)
            return
        self._pre_echoed_queue_messages.appendleft(text)
        self._queue.appendleft(text)
        self._sync_queue_panel()
        await self._interrupt_active_turn()

    async def _drain_queue(self) -> None:
        self._drain_scheduled = False
        self._invalidate_image_paste()
        self._busy = True
        drain_task = asyncio.current_task()
        try:
            while self._queue and not self._client_closing:
                await self._interrupt_done.wait()
                if self._client_closing or self._editing_queue():
                    break
                messages = self._take_queued_messages()
                if not messages:
                    continue
                message = "\n\n".join(messages)
                echo = not self._consume_pre_echoed_queue_message(message)
                turn_task = asyncio.create_task(self._run_turn(message, echo=echo), name="agent-turn")
                self._active_turn_task = turn_task
                try:
                    await turn_task
                except asyncio.CancelledError:
                    if drain_task is not None and drain_task.cancelling():
                        turn_task.cancel()
                        raise
                    # Esc cancels only the active turn. The queue drain must
                    # continue so intervention messages can run immediately.
                    continue
                finally:
                    if self._active_turn_task is turn_task:
                        self._active_turn_task = None
        finally:
            self._busy = False
            self._drain_scheduled = False
            self._sync_queue_panel()
            if not self._queue:
                await self._refresh_backend_status()
            self._current_assistant = None
            self._current_assistant_record_index = None
            self._active_turn_task = None
            self._stop_thinking_indicator()
            self._set_status("等待人工确认" if self._backend_status.get("pending_approval") else "就绪")

    async def _interrupt_active_turn(self, target: InterruptTarget | None = None) -> None:
        if self._client_closing:
            return
        if target is None:
            if self._interrupting:
                return
            target = self._claim_interrupt()
        self._set_status("正在介入" if target.count else "正在中断")
        try:
            try:
                event = await self.backend.interrupt()
                if event.kind == "interrupted" and target.task is None:
                    wait_for_idle = getattr(self.backend, "wait_for_idle_after_interrupt", None)
                    if callable(wait_for_idle):
                        await wait_for_idle()
            except Exception as error:
                await self._add_message(_format_error_text(str(error)), role="error")
                self._set_status("中断失败")
                return
            if self._client_closing:
                return
            if event.kind != "interrupted":
                await self._add_message(event.text or "未收到中断确认", role="error")
                self._set_status("中断失败")
                return

            # Let an in-flight mount commit before retiring its tool or reply.
            async with self._transcript_lock:
                if self._client_closing:
                    return
                if target.turn_id is not None:
                    self._suppressed_turn_ids.add(target.turn_id)
                queued_count, intervention_text = self._promote_queue_for_intervention(target.count)
                self._stop_thinking_indicator()
                self._finalize_current_assistant()
                self._mark_active_tools_interrupted()
            if target.task is not None and not target.task.done():
                target.task.cancel()
            await self._add_message(
                _format_interruption_text(event.text, queued_count=queued_count, intervention_text=intervention_text),
                role="meta",
            )
            await self._refresh_backend_status()
            self._set_status(f"已介入 {queued_count} 条" if intervention_text else "就绪")
        finally:
            self._interrupt_done.set()
            self._render_status()
        if self._queue and not self._busy:
            self._schedule_queue_drain()

    async def _run_turn(self, message: str, *, echo: bool = False) -> None:
        self._last_progress = None
        self._turn_sequence += 1
        turn_id = self._turn_sequence
        self._active_turn_id = turn_id
        self._turn_started_at = monotonic()
        self._current_assistant = None
        self._active_summary = TurnSummary(message=message)
        rejecting = self._escape_decision is EscapeOperation.REJECT and _is_approval_command(message)
        self._start_thinking_indicator("正在思考")
        try:
            if self._client_closing:
                return
            # The cancellable turn owns the echo too. Esc during a slow mount
            # must settle before the backend can receive this message.
            if echo:
                await self._add_message(message, role="user")
            await self._interrupt_done.wait()
            if self._client_closing or turn_id in self._suppressed_turn_ids:
                return
            stream = self.backend.stream(message)
            async with aclosing(stream):
                async for client_event in stream:
                    if self._interrupting:
                        await self._interrupt_done.wait()
                    if turn_id in self._suppressed_turn_ids or self._client_closing:
                        continue
                    # The backend emits the old approval snapshot and turn/start
                    # before dispatching /reject. Neither confirms the decision.
                    if rejecting and not (
                        client_event.kind == "status"
                        or (client_event.kind == "context_updated" and client_event.data.get("pending_approval"))
                        or (client_event.kind == "activity" and (
                            client_event.data.get("source_kind") == "context_updated"
                            or (client_event.data.get("source_kind") == "turn" and client_event.data.get("phase") == "start")
                        ))
                    ):
                        # The rejection has reached the backend. Its continuation
                        # must be interruptible even if the model is still busy.
                        self._escape_decision = None
                        rejecting = False
                    await self._handle_client_event(client_event)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._interrupt_done.wait()
            if turn_id not in self._suppressed_turn_ids:
                await self._handle_client_event(
                    ClientEvent(
                        "error",
                        text=format_error_for_terminal(error, project_root=self.project_root),
                    )
                )
        finally:
            if self._interrupting and turn_id not in self._suppressed_turn_ids:
                try:
                    await self._interrupt_done.wait()
                except asyncio.CancelledError:
                    if turn_id not in self._suppressed_turn_ids:
                        raise
            if rejecting:
                self._escape_decision = None
            summary = self._active_summary
            if summary is not None and turn_id not in self._suppressed_turn_ids:
                await self._emit_turn_summary(summary)
            self._active_summary = None
            self._last_progress = None
            self._suppressed_turn_ids.discard(turn_id)
            if self._active_turn_id == turn_id:
                self._active_turn_id = None
                self._turn_started_at = None
            if self._active_turn_task is asyncio.current_task():
                self._active_turn_task = None
            self._finalize_current_assistant()
            self._stop_thinking_indicator()

    async def _handle_client_event(self, event: ClientEvent) -> None:
        if event.kind == "status":
            self._start_thinking_indicator(event.text or "正在处理")
            return
        if event.kind == "context_updated":
            self._status_revision += 1
            self._backend_status = dict(event.data)
            self._sync_work_plan_from_status()
            self._render_status()
            return
        if event.kind == "work_plan_updated":
            self._record_turn_event(event)
            self._work_plan.update_plan(
                event.data.get("items"), summary=event.data.get("summary", ""), goal=event.data.get("goal"),
            )
            text = self._work_plan.progress()
            progress = self._last_progress
            if progress is None:
                progress = await self._add_message(text, role="activity")
                progress.add_class("work-progress")
                self._last_progress = progress
            else:
                # Only the display is compacted. Keep every update in /export.
                self._transcript_records.append(("activity", text))
                if progress.text != text:
                    progress.text = text
                    progress.update(progress._renderable())
                    self._transcript.note_output()
            return
        if event.kind == "activity":
            if _should_record_activity_event(event):
                self._record_turn_event(event)
            if _should_render_activity_event(event):
                text = _format_activity_event(event)
                if event.data.get("source_kind") == "work_plan_updated":
                    self._transcript_records.append(("activity", text))
                else:
                    await self._add_message(text, role="activity")
            return
        if event.kind == "assistant_delta":
            self._record_turn_event(event)
            self._pause_thinking_indicator()
            self._last_progress = None
            if self._current_assistant is None:
                self._current_assistant = await self._add_message("", role="assistant", streaming=True)
                self._current_assistant_record_index = len(self._transcript_records) - 1
            self._transcript.note_output()
            self._current_assistant.append(event.text)
            self._sync_current_assistant_record(self._current_assistant.text)
            return
        if event.kind == "assistant_done":
            self._record_turn_event(event)
            self._finalize_current_assistant()
            self._stop_thinking_indicator()
            return
        if event.kind in ("tool_started", "tool_finished"):
            self._record_turn_event(event)
            await self._handle_tool_event(event)
            # Calls of the same name share a queue, but can straddle other tools.
            active = min(
                self._active_tools, key=lambda name: self._active_tools[name][0][1].record_index,
                default=None,
            )
            label = "正在" + tool_action(active) if active else "正在思考"
            if not self._thinking or self._status_message != label:
                self._start_thinking_indicator(label)
            return
        if event.kind == "system_output":
            verification = event.data.get("verification")
            if verification == "result" and self._active_summary is not None:
                self._active_summary.verification_result = True
            role = "verification" if verification in ("proposal", "result") else "meta"
            await self._add_message(event.text, role=role)
            return
        if event.kind == "plan_progress":
            self._record_turn_event(event)
            await self._add_message(event.text, role="plan")
            return
        if event.kind == "file_changed":
            self._record_turn_event(event)
            await self._add_message(event.text or _format_file_change_event(event), role="file")
            return
        if event.kind == "diff":
            self._record_turn_event(event)
            await self._add_message(event.text or _format_diff_event(event), role="diff")
            return
        if event.kind == "artifact":
            self._record_turn_event(event)
            await self._add_message(event.text or _format_artifact_event(event), role="artifact")
            return
        if event.kind == "approval_requested":
            # Two successive requests may use exactly the same prompt.
            self._wait_sequence += 1
            self._status_revision += 1
            self._expire_approval_choice()
            self._record_turn_event(event)
            self._stop_thinking_indicator()
            self._set_status("等待人工确认")
            prompt = _format_approval_text(
                event.text,
                approval_kind=str(event.data.get("approval_kind") or ""),
                wait_type=str(event.data.get("wait_type") or ""),
            )
            if event.data.get("approval_kind") in ("tool_approval", "active_wait"):
                self._approval_notice.set_request(prompt, event.data)
            else:
                self._approval_notice.set_request()
            self._sync_composer_height()
            await self._add_message(prompt, role="approval")
            self._backend_status["pending_approval"] = True
            self._backend_status["pending_approval_kind"] = str(event.data.get("approval_kind") or "")
            if self._pending_approval_kind() == "active_wait":
                self._backend_status["active_wait"] = {
                    "wait_type": str(event.data.get("wait_type") or ""),
                    "prompt": str(event.data.get("wait_prompt") or event.text or ""),
                }
            self._render_status()
            return
        if event.kind == "error":
            self._record_turn_event(event)
            self._stop_thinking_indicator()
            await self._add_message(_format_error_text(event.text), role="error")
            return
        if event.kind == "interrupted":
            self._stop_thinking_indicator()
            await self._add_message(event.text or "已中断当前任务。", role="meta")
            return
        if event.kind == "exit_requested":
            self._stop_thinking_indicator()
            self._set_status(event.text or "正在关闭")
            await self.action_quit()

    async def _add_message(
        self, text: str, *, role: str, streaming: bool = False, incoming: bool = True,
    ) -> MessageBlock:
        async with self._transcript_lock:
            block = _message_block_type(role)(
                text, role=role, streaming=streaming,
                markdown=self._transcript.markdown if role == "assistant" else None,
            )
            self._welcome.display = False
            ordinal = await self._transcript.append_block(block, incoming=incoming and role != "user")
            if role in ("user", "assistant"):
                self._message_locations.append((len(self._transcript_records), ordinal))
            self._last_tool = None
            self._last_progress = None
            self._transcript_records.append((role, text))
            self._welcome.display = False
            return block

    async def _show_query(self, text: str, *, role: str = "meta") -> None:
        block = await self._add_message(text, role=role, incoming=False)
        self.call_after_refresh(self._transcript.reveal_block, block)

    def _sync_current_assistant_record(self, text: str) -> None:
        index = self._current_assistant_record_index
        if index is None or index < 0 or index >= len(self._transcript_records):
            return
        role, _ = self._transcript_records[index]
        if role != "assistant":
            return
        self._transcript_records[index] = (role, text)

    def _finalize_current_assistant(self) -> None:
        if self._current_assistant is not None:
            self._current_assistant.finalize()
            self._transcript.finalized(self._current_assistant)
        self._current_assistant = None
        self._current_assistant_record_index = None

    async def _handle_tool_event(self, event: ClientEvent) -> None:
        async with self._transcript_lock:
            self._last_progress = None
            name = _tool_event_name(event)
            pending = self._active_tools.get(name)
            if event.kind == "tool_finished" and pending:
                block, call = pending.popleft()
                if not pending:
                    del self._active_tools[name]
                block.finish(call, event, show_details=self._show_tool_details)
                if not block.running:
                    self._transcript.finalized(block)
                self._transcript.note_output()
                self._update_tool_record(call)
                return

            block = self._last_tool
            call = ToolCall(event, len(self._transcript_records))
            self._tool_calls.append(call)
            self._transcript_records.append(("tool", call.record(self._show_tool_details)))
            if block is None or block.tool_name != name:
                block = ToolBlock([call], show_details=self._show_tool_details)
                self._last_tool = block
                self._welcome.display = False
                await self._transcript.append_block(block)
            else:
                block.add_call(call, show_details=self._show_tool_details)
                self._transcript.note_output()
            if event.kind == "tool_started":
                self._active_tools.setdefault(name, deque()).append((block, call))

    def _update_tool_record(self, call: ToolCall) -> None:
        text = call.record(self._show_tool_details)
        self._transcript_records[call.record_index] = ("tool", text)

    def _mark_active_tools_interrupted(self) -> None:
        for name, queue in self._active_tools.items():
            for block, call in queue:
                event = ClientEvent(
                    "tool_finished", title=name, text="已中断", data={"phase": "failed", "ok": False},
                )
                block.finish(call, event, show_details=self._show_tool_details)
                if not block.running:
                    self._transcript.finalized(block)
                self._update_tool_record(call)
        self._active_tools.clear()

    def _record_turn_event(self, event: ClientEvent) -> None:
        summary = self._active_summary
        if summary is None:
            return
        if event.kind == "assistant_delta":
            summary.assistant_chars += len(event.text or "")
            return
        if event.kind == "tool_started":
            _append_unique(summary.tools_started, _tool_event_name(event))
            return
        if event.kind == "tool_finished":
            name = _tool_event_name(event)
            if _tool_phase(event) == "failed":
                _append_unique(summary.tools_failed, name)
            else:
                _append_unique(summary.tools_done, name)
            return
        if event.kind == "plan_progress":
            if _resolves_pending_approval(event.text):
                summary.approvals.clear()
            _append_limited(summary.plan_events, event.text, limit=8)
            return
        if event.kind == "work_plan_updated":
            _append_limited(summary.plan_events, "工作计划已更新", limit=8)
            return
        if event.kind == "activity":
            if not _should_record_activity_event(event):
                return
            _append_limited(summary.activities, event.text or _format_activity_event(event), limit=10)
            return
        if event.kind == "file_changed":
            _append_unique(summary.files, event.text or _format_file_change_event(event))
            return
        if event.kind == "diff":
            _append_unique(summary.diffs, _format_diff_event(event))
            return
        if event.kind == "artifact":
            _append_unique(summary.artifacts, event.text or _format_artifact_event(event))
            return
        if event.kind == "system_output":
            if _resolves_pending_approval(event.text):
                summary.approvals.clear()
            return
        if event.kind == "approval_requested":
            _append_limited(summary.approvals, _single_line_preview(event.text, limit=100), limit=4)
            return
        if event.kind == "error":
            _append_limited(summary.errors, _single_line_preview(event.text, limit=120), limit=4)

    async def _emit_turn_summary(self, summary: TurnSummary) -> None:
        if summary.verification_result or not summary.has_visible_work():
            return
        text = _format_turn_summary(summary)
        pending = self._backend_status.get("pending_approval")
        if summary.assistant_chars or (summary.approvals and pending) or self._summary_repeats_output(summary):
            self._transcript_records.append(("summary", text))
        else:
            await self._add_message(text, role="summary")

    def _summary_repeats_output(self, summary: TurnSummary) -> bool:
        # Keep the fallback for mixed turns, unfinished calls and resumed waits.
        if any((summary.approvals, summary.activities, summary.plan_events, summary.files,
                summary.diffs, summary.artifacts, summary.tools_failed, self._active_tools)):
            return False
        if summary.errors:
            return not (summary.tools_started or summary.tools_done)
        return bool(summary.tools_done) and not self._backend_status.get("pending_approval")

    def _promote_queue_for_intervention(self, count: int | None = None) -> tuple[int, str]:
        count = len(self._queue) if count is None else count
        if not count:
            return 0, ""
        messages = [self._queue.popleft() for _ in range(count)]
        intervention_text = "\n\n".join(message.strip() for message in messages if message.strip())
        if intervention_text:
            self._queue.appendleft(Intervention(intervention_text))
        self._sync_queue_panel()
        return len(messages), intervention_text

    def _enqueue_user_message(self, text: str) -> None:
        self._queue.append(text)
        self._sync_queue_panel()

    def _image_command_pending(self) -> bool:
        # A queued /image attaches to the following input only when executed.
        current = self._active_summary.message if self._active_summary else ""
        return any(line.lstrip().lower().split(maxsplit=1)[:1] == ["/image"] for line in (current, *self._queue))

    def action_show_queue(self) -> None:
        if self._queue and self.screen is self.default_screen:
            self.query_one(Composer).focus()
            panel = QueuePanel(list(self._queue))

            def resume_edit(_: None) -> None:
                if panel.editing is not None and self._queue:
                    self._schedule_queue_drain()

            self.push_screen(panel, resume_edit)

    def _editing_queue(self) -> bool:
        return isinstance(self.screen, QueuePanel) and self.screen.editing is not None

    def can_edit_queued(self, message: str) -> bool:
        return (
            isinstance(message, QueuedPrompt) and not self._client_closing and not self._interrupting
            and not self._backend_status.get("pending_approval") and not self._backend_status.get("pending_attachments")
            and any(item is message for item in self._queue)
        )

    def change_queued(self, message: QueuedPrompt, replacement: str | None) -> bool:
        # No await between rechecking identity and changing the live queue.
        if not self.can_edit_queued(message):
            return False
        index = next(i for i, item in enumerate(self._queue) if item is message)
        if replacement is None:
            del self._queue[index]
        elif QueuedPrompt.accepts(replacement):
            self._queue[index] = QueuedPrompt(replacement)
        else:
            return False
        self._sync_queue_panel()
        return True

    def _take_queued_messages(self) -> list[str]:
        messages: list[str] = []
        while self._queue and not messages:
            first = self._queue.popleft()
            if not first.strip():
                continue
            messages.append(first)
            if isinstance(first, Intervention) or _is_command_input(first):
                break
            while self._queue and not isinstance(self._queue[0], Intervention) and not _is_command_input(self._queue[0]):
                next_message = self._queue.popleft()
                if next_message.strip():
                    messages.append(next_message)
        self._sync_queue_panel()
        return messages

    def _consume_pre_echoed_queue_message(self, message: str) -> bool:
        if not self._pre_echoed_queue_messages:
            return False
        if self._pre_echoed_queue_messages[0] == message:
            self._pre_echoed_queue_messages.popleft()
            return True
        try:
            self._pre_echoed_queue_messages.remove(message)
            return True
        except ValueError:
            return False

    def _schedule_queue_drain(self) -> None:
        if self._busy or self._drain_scheduled or self._client_closing or self._interrupting:
            return
        self._drain_scheduled = True
        self.run_worker(self._drain_queue(), name="agent-turns", exclusive=True)

    def action_show_shortcuts(self) -> None:
        if self.screen is self.default_screen:
            self.push_screen(ShortcutPanel())

    def action_preview_images(self) -> None:
        files = self._backend_status.get("pending_image_files")
        if files and self.screen is self.default_screen:
            self.push_screen(ImagePreview(files))

    def action_follow_output(self) -> None:
        if self.screen is not self.default_screen:
            return
        self._transcript.scroll_end(animate=False)
        self.query_one(Composer).focus()

    def _set_status(self, text: str) -> None:
        self._status_message = text
        self._render_status()

    def _start_thinking_indicator(self, text: str = "正在思考") -> None:
        if not self._thinking:
            self._thinking_tick = 0
        self._thinking = True
        self._assistant_idle_ticks = 0
        self._status_message = _thinking_base_text(text)
        timer = self._thinking_timer
        if timer is not None:
            timer.resume()
        self._render_status()

    def _pause_thinking_indicator(self) -> None:
        self._assistant_idle_ticks = 0
        if self._thinking:
            self._thinking = False
            self._status_message = "正在回复"
            self._render_status()

    def _stop_thinking_indicator(self) -> None:
        self._thinking = False
        self._assistant_idle_ticks = 0
        timer = self._thinking_timer
        if timer is not None:
            timer.pause()

    def _tick_thinking_indicator(self) -> None:
        if self._thinking:
            self._thinking_tick += 1
            self._render_status()
            return
        if self._busy and self._current_assistant is not None:
            self._render_status()
            self._assistant_idle_ticks += 1
            if self._assistant_idle_ticks >= THINKING_IDLE_TICKS:
                self._start_thinking_indicator("正在思考")

    def _render_status(self) -> None:
        try:
            status = self.query_one("#status", Static)
            line = self._format_status_line()
            waiting = bool(self._backend_status.get("pending_approval"))
            status.set_class(waiting, "waiting")
            status.set_class(not waiting and (self._busy or self._thinking), "working")
            if status.content != line:
                status.update(line)
        except NoMatches:
            pass

    def _sync_welcome(self) -> None:
        show = (
            not self._transcript_records and not self._busy and not self._queue
            and not self._backend_status.get("pending_approval") and not self._approval_notice.display
            and self.size.width >= 44 and self.size.height >= 16
            and not self.query_one(Composer).text
        )
        if show:
            self._welcome.update(welcome_text(self._backend_status, self.project_root))
        if self._welcome.display != show:
            self._welcome.display = show

    def _sync_work_plan_from_status(self) -> None:
        data = self._backend_status
        if not isinstance(data, dict):
            return
        context_state = data.get("context_state") if isinstance(data.get("context_state"), dict) else {}
        thread_id = str(data.get("thread_id") or "").strip()
        switched = bool(thread_id and self._work_plan_thread_id and thread_id != self._work_plan_thread_id)
        if isinstance(self.screen, SessionPanel) and (switched or not self._can_browse_sessions()):
            self.screen.dismiss()
        if isinstance(self.screen, ImagePreview) and (switched or self.screen.files != data.get("pending_image_files")):
            self.screen.dismiss()
        notice = self._approval_notice
        wait = data.get("active_wait") or {}
        if not data.get("pending_approval") and self._status_message in (
            "等待人工确认", "正在停止等待", "正在拒绝审批",
        ):
            self._status_message = "正在处理" if self._busy else "就绪"
        if self._has_active_wait() and wait.get("prompt"):
            # A resumed wait may arrive as a status snapshot without a new event.
            wait_type = wait.get("wait_type", "")
            if switched or notice.wait_key != (wait_type, wait["prompt"]):
                self._wait_sequence += 1
                prompt = _format_approval_text(wait["prompt"], approval_kind="active_wait", wait_type=wait_type)
                notice.set_request(prompt, {
                    "approval_kind": "active_wait", "wait_prompt": wait["prompt"], "wait_type": wait_type,
                })
                self._sync_composer_height()
        elif notice.display and (switched or notice.waiting or not self._is_tool_approval_pending()):
            self._wait_sequence += 1
            notice.set_request()
            self._sync_composer_height()
        self._sync_welcome()
        if not self._has_active_wait():
            self._answered_wait = None
        if switched or not self._can_choose_approval():
            self._expire_approval_choice()
        if switched:
            self._invalidate_image_paste()
            # A pending submission from the old thread is no longer editable.
            self._queue = deque(str(item) if isinstance(item, QueuedPrompt) else item for item in self._queue)
            if isinstance(self.screen, (ImagePathPanel, QueuePanel)):
                self.screen.dismiss()
            self._prompt_history.clear()
            self.query_one(Composer).history.clear()
            self._message_locations = []
            self._last_progress = None
            self._transcript.cancel_jump()
            if isinstance(self.screen, SearchPanel) and (self.screen.history or self.screen.find):
                self.screen.dismiss()
        if thread_id:
            self._work_plan_thread_id = thread_id
        if not switched and "work_plan_items" not in context_state and "work_plan_summary" not in context_state:
            return
        self._work_plan.update_plan(
            context_state.get("work_plan_items"),
            summary=context_state.get("work_plan_summary", ""),
            goal=context_state.get("work_plan_goal"),
        )

    def _sync_queue_panel(self) -> None:
        try:
            self.query_one("#pending_queue_panel", PendingQueuePanel).update_queue(list(self._queue))
            if isinstance(self.screen, QueuePanel):
                self.screen.queue_changed()
            self._render_status()
            self._sync_composer_height()
        except NoMatches:
            return

    def _active_turn_input_context(self) -> dict[str, Any]:
        data = self._backend_status if isinstance(self._backend_status, dict) else {}
        context_state = data.get("context_state") if isinstance(data.get("context_state"), dict) else {}
        active_wait = data.get("active_wait") if isinstance(data.get("active_wait"), dict) else {}
        return {
            "client": {
                "busy": self._busy,
                "status": self._status_message,
                "queued_count": len(self._queue),
                "queue_preview": list(self._queue)[:3],
                "pending_approval": bool(data.get("pending_approval")),
                "pending_approval_kind": self._pending_approval_kind(),
            },
            "active_wait": {
                "wait_type": active_wait.get("wait_type", ""),
                "prompt": active_wait.get("prompt", ""),
            },
            "context_state": {
                key: context_state.get(key)
                for key in (
                    "current_plan_path",
                    "current_debug_workspace",
                    "latest_output_dir",
                    "work_plan_summary",
                    "latest_plan_quality_review_ok",
                    "latest_plan_quality_review_next_action",
                )
                if context_state.get(key)
            },
            "work_plan": self._work_plan.render_text(compact=True),
        }

    async def _refresh_backend_status(self) -> None:
        # A concurrent refresh, context change or approval supersedes this read.
        self._status_revision += 1
        revision = self._status_revision
        try:
            snapshot = await self.backend.status_snapshot()
        except Exception:
            return
        if not self.is_running or self._client_closing or revision != self._status_revision:
            return
        self._backend_status = snapshot
        self._sync_work_plan_from_status()
        self._render_status()

    def _sync_composer_height(self) -> None:
        try:
            composer = self.query_one("#composer", Composer)
        except NoMatches:
            return
        height = self.size.height
        short = height < 10
        self.query_one("#input_panel").set_class(short, "short")
        # Reserve one status row, three transcript rows and (when present) the queue.
        available = height - 4 - int(bool(self._queue)) - (0 if short else 3)
        available -= int(self._transcript.latest.display)
        if self._approval_notice.display:
            available -= self._approval_notice.rows
        palette = self._palette()
        if palette.commands == APPROVAL_CHOICES:
            composer.placeholder = "选择整批操作，Enter 填入命令"
        elif self.size.width < 36:
            composer.placeholder = "/ 命令 · F1 帮助"
        elif self.size.width < 58:
            composer.placeholder = "/ 命令 · Enter 发送 · F1 帮助"
        else:
            composer.placeholder = "/ 命令 · Enter 发送 · Shift+Enter 换行 · F1 帮助"
        palette.set_visible_rows(max(1, min(COMMAND_PALETTE_VISIBLE_ROWS, available - 1)))
        available -= len(palette.visible_commands())
        lines = min(composer.wrapped_document.height, available, COMPOSER_MAX_LINES)
        composer.styles.height = max(COMPOSER_MIN_LINES, lines)
        self.call_after_refresh(self._sync_input_cursor)

    def _sync_command_palette(self) -> None:
        try:
            composer = self.query_one("#composer", Composer)
        except NoMatches:
            return
        if self._is_tool_approval_pending() and _is_approval_command(composer.text):
            self._approval_draft = True
        elif self._approval_draft and not _is_approval_command(composer.text):
            # Removing a decision also discards its undo transaction.
            composer.history.clear()
            self._approval_draft = False
            self._approval_expired = False
            self._render_status()
        commands = self._filter_contextual_commands(client_command_suggestions(composer.text))
        palette = self._palette()
        if not composer.text and palette.commands == APPROVAL_CHOICES and self._can_choose_approval():
            return
        if commands != palette.commands:
            palette.show_commands(commands)
            self._render_status()
        elif self._is_tool_approval_pending():
            self._render_status()

    def _filter_contextual_commands(self, commands: list[ClientCommandSpec]) -> list[ClientCommandSpec]:
        if not commands:
            return []
        if not self._is_palette_contextual():
            return [command for command in commands if command.name not in CONTEXTUAL_COMMANDS]
        return [
            command
            for command in commands
            if command.name not in CONTEXTUAL_COMMANDS or self._contextual_command_available(command.name)
        ]

    def _is_palette_contextual(self) -> bool:
        return self._is_tool_approval_pending()

    def _has_active_wait(self) -> bool:
        if not self._backend_status.get("pending_approval"):
            return False
        kind = self._pending_approval_kind()
        return kind == "active_wait" or (kind == "" and self._busy)

    def _contextual_command_available(self, name: str) -> bool:
        if name in APPROVAL_COMMANDS:
            return self._is_tool_approval_pending()
        return True

    def _pending_approval_kind(self) -> str:
        return str(self._backend_status.get("pending_approval_kind") or "").strip()

    def _is_tool_approval_pending(self) -> bool:
        return bool(self._backend_status.get("pending_approval")) and self._pending_approval_kind() == "tool_approval"

    def action_approval_details(self) -> None:
        notice = self._approval_notice
        if notice.prompt and self._backend_status.get("pending_approval") and self.screen is self.default_screen:
            self.push_screen(ApprovalDetails(notice.prompt, waiting=notice.waiting))

    def _can_choose_approval(self) -> bool:
        return (
            self._is_tool_approval_pending() and not self._busy and not self._backend_status.get("busy")
            and not self._queue and not self._drain_scheduled and not self._interrupting
            and self._escape_decision is None
        )

    def _expire_approval_choice(self) -> None:
        if isinstance(self.screen, SearchPanel) and self.screen.contextual:
            self.screen.dismiss()
        if self._palette().commands == APPROVAL_CHOICES:
            self._hide_command_palette()
        composer = self.query_one(Composer)
        if self._approval_draft or (self._is_tool_approval_pending() and _is_approval_command(composer.text)):
            self._approval_draft = True
            self._approval_expired = True
            if composer.text.strip().lower() in {"/approve", "/reject"}:
                composer.load_text("")

    def _hide_command_palette(self) -> None:
        try:
            palette = self._palette()
            if palette.display:
                palette.hide()
                self._sync_composer_height()
                self._render_status()
        except NoMatches:
            return

    def _palette(self) -> CommandPalette:
        return self.query_one("#command_palette", CommandPalette)

    def _handle_palette_submit_completion(self, text: str) -> bool:
        palette = self._palette()
        selected = palette.selected_command()
        if selected is None:
            return False
        if palette.commands == APPROVAL_CHOICES:
            if not text and self._can_choose_approval() and not self.query_one(Composer).text:
                self._fill_command(selected)
                return True
            self._hide_command_palette()
            return False
        if not _is_palette_input(text) or selected.name == text[1:].lower():
            return False
        self._fill_command(selected)
        return True

    def _fill_command(self, command: ClientCommandSpec) -> None:
        composer = self.query_one(Composer)
        self._approval_draft = command.name in APPROVAL_COMMANDS
        self._approval_expired = False
        composer.load_text(f"/{command.name} ")
        _move_composer_cursor_to_end(composer)
        self._sync_composer_height()
        self._hide_command_palette()

    def _open_message_search(self) -> None:
        locations = self._message_locations

        def find(query: str) -> Iterator[MessageHit]:
            for record, ordinal in reversed(locations):
                if locations is not self._message_locations:
                    return
                role, text = self._transcript_records[record]
                pos = text.casefold().find(query) if query else 0
                if pos < 0 or not text:
                    continue
                start = max(0, pos - 6)
                snippet = ("…" if start else "") + text[start:start + 180].replace("\n", " ")
                speaker = "你" if role == "user" else "助手"
                yield MessageHit(ordinal, f"{ordinal + 1} {speaker}  {snippet}")

        def accept(hit: MessageHit | None) -> None:
            if hit is not None and locations is self._message_locations:
                self._transcript.reveal_message(hit.ordinal)

        self.push_screen(SearchPanel([], find=find), accept)

    def _open_search(self, *, history: bool) -> None:
        if history:
            if self._backend_status.get("pending_approval"):
                return
            entries = self._prompt_history.snapshot()
        else:
            entries = [command for command in all_client_commands() if command.name not in CONTEXTUAL_COMMANDS]
            if self._can_choose_approval():
                entries.extend(APPROVAL_CHOICES)
        self.push_screen(SearchPanel(entries), self._accept_search)

    def _accept_search(self, item: ClientCommandSpec | str | None) -> None:
        if isinstance(item, ClientCommandSpec):
            if item.scope != "approval" or self._can_choose_approval():
                self._fill_command(item)
        elif item is not None and not self._backend_status.get("pending_approval"):
            self._prompt_history.reset_navigation()
            composer = self.query_one(Composer)
            composer.load_text(item)
            _move_composer_cursor_to_end(composer)

    def _can_browse_sessions(self) -> bool:
        return not (
            self._client_closing or self._busy or self._drain_scheduled or self._interrupting or self._queue
            or self._backend_status.get("busy") or self._backend_status.get("pending_approval")
        )

    def _open_sessions(self) -> None:
        thread = self._work_plan_thread_id
        attachments = self._backend_status.get("pending_attachments", 0)
        panel = SessionPanel(self.backend, thread, attachments)

        def select(identifier: str | None) -> None:
            if not identifier or not self._can_browse_sessions() or (thread and thread != self._work_plan_thread_id):
                return
            composer = self.query_one(Composer)
            if composer.text:
                return
            # Never turn a stored thread ID into a /resume --task selector.
            if (
                identifier != identifier.strip() or len(identifier.splitlines()) != 1
                or identifier.split(maxsplit=1)[:1] == ["--task"]
            ):
                self._set_status("该会话 ID 无法用 /resume 直接恢复")
                return
            composer.load_text(f"/resume {identifier}")
            _move_composer_cursor_to_end(composer)

        self.push_screen(panel, select)

    async def _handle_local_command(self, text: str) -> bool:
        if text.strip().lower() == "/sessions" and self._can_browse_sessions():
            self._open_sessions()
            return True
        command, arg = _parse_local_command(text)
        if command is None:
            return False
        if command == "help":
            self._open_search(history=False)
            return True
        if command == "status":
            if arg:
                await self._show_query("用法：/status", role="error")
                return True
            await self._refresh_backend_status()
            await self._show_query(
                _format_client_status_snapshot(
                    self._backend_status,
                    queued_count=len(self._queue),
                    busy=self._busy,
                ),
                role="meta",
            )
            return True
        if command == "plan":
            await self._show_query(self._work_plan.render_text())
            return True
        if command == "clear":
            await self._clear_transcript()
            return True
        if command == "copy-last":
            try:
                path = self._write_last_assistant_message(arg)
            except Exception as error:
                await self._add_message(str(error), role="error")
                return True
            await self._add_message(f"最近一条 AI 回复已写入：{path}", role="meta")
            return True
        if command == "details":
            self._show_tool_details = not self._show_tool_details
            state = "开启" if self._show_tool_details else "关闭"
            self._rerender_tool_blocks()
            await self._add_message(f"工具细节显示：{state}", role="meta")
            return True
        if command == "export":
            try:
                path = self._export_transcript(arg)
            except Exception as error:
                await self._add_message(str(error), role="error")
                return True
            await self._add_message(f"已导出当前对话：{path}", role="meta")
            return True
        if command == "exit":
            self._stop_thinking_indicator()
            self._set_status("正在关闭")
            await self.action_quit()
            return True
        return False

    async def _paste_from_clipboard(self, composer: Composer, sequence: int | None) -> None:
        self._log_composer_input_debug("clipboard_image_probe_start", composer_text=_text_debug_payload(composer.text))
        if self._busy:
            self._set_status("AI 正在处理，图片请在当前回复结束后粘贴")
            await self._add_message("当前 AI 正在处理，图片请在回复结束后再粘贴。", role="meta")
            return
        revision = self._image_paste_revision
        draft, selection = composer.text, composer.selection

        def current() -> bool:
            return (
                revision == self._image_paste_revision and not self._client_closing
                and not self._busy and not self._drain_scheduled and not self._queue
                and self.screen is self.default_screen and composer.has_focus
                and composer.text == draft and composer.selection == selection
            )

        def check_source() -> None:
            windows_clipboard.check_sequence(sequence)

        try:
            commit = await self.backend.prepare_clipboard_images(check_source)
            if not current():
                return
            check_source()
            # Commit and insert in a single event-loop step. A stale probe must
            # never register an attachment for the next message.
            placeholders = commit()
        except Exception as error:
            if not current():
                return
            self._log_composer_input_debug("clipboard_image_probe_error", error=type(error).__name__)
            await self._add_message(str(error), role="error")
            return
        self._log_composer_input_debug(
            "clipboard_image_probe_result",
            placeholder_count=len(placeholders),
            composer_text=_text_debug_payload(composer.text),
        )
        if not placeholders:
            return
        _insert_attachment_placeholders(composer, placeholders)
        self._log_composer_input_debug(
            "clipboard_image_placeholders_inserted",
            placeholder_count=len(placeholders),
            composer_text=_text_debug_payload(composer.text),
        )
        self._sync_composer_height()
        self._sync_command_palette()
        self._set_status(f"已添加图片 {' '.join(placeholders)}")
        await self._refresh_backend_status()

    def _log_composer_input_debug(self, phase: str, **fields: Any) -> None:
        if not self._input_debug_enabled:
            return
        event = {
            "timestamp": datetime.now().isoformat(timespec="milliseconds"),
            "phase": phase,
            "fields": _json_safe_debug_payload(fields),
        }
        try:
            self._input_debug_path.parent.mkdir(parents=True, exist_ok=True)
            with self._input_debug_path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except Exception:
            return

    async def _clear_transcript(self) -> None:
        async with self._transcript_lock:
            if self._current_assistant is not None:
                self._current_assistant.cancel_refresh()
            self._current_assistant = None
            self._current_assistant_record_index = None
            self._last_tool = None
            self._last_progress = None
            self._active_tools.clear()
            self._tool_calls.clear()
            if self._active_summary is not None:
                # Keep the running turn, but don't re-export work cleared from its history.
                self._active_summary = TurnSummary(
                    message=self._active_summary.message,
                    verification_result=self._active_summary.verification_result,
                )
            self._message_locations = []
            if isinstance(self.screen, SearchPanel) and self.screen.find:
                self.screen.dismiss()
            self._transcript_records.clear()
            self._pre_echoed_queue_messages.clear()
            await self._transcript.clear_blocks()
            self._sync_welcome()
            if not self._busy:
                self._set_status("已清空")

    def _format_status_line(self) -> str:
        data = self._backend_status
        status = self._display_status_message()
        pending = data.get("pending_approval")
        if pending and not _is_active_input_status(status) and not self._interrupting and status not in (
            "正在拒绝审批", "正在停止等待", "停止等待失败",
        ):
            status = "等待工具审批" if self._is_tool_approval_pending() else "等待人工确认"
        if self._palette().commands == APPROVAL_CHOICES:
            return "↑↓ 选择  Enter 填入  Esc 收起"
        if self._approval_expired:
            return "审批已变化，请清空后重新选择"
        if not pending and not self._busy and data.get("pending_attachments"):
            draft = self.query_one(Composer).text
            if draft.lstrip().lower().startswith("/resume "):
                return f"恢复会清除 {data['pending_attachments']} 张待发图片"
        parts = [status]
        operation = EscapeOperation.DISMISS if self._palette().display else self._escape_operation()
        if operation is EscapeOperation.REJECT:
            if self._approval_draft:
                parts.append("Enter 提交")
            elif self._can_choose_approval() and not self.query_one(Composer).text:
                parts.append("Tab 选择")
        if operation:
            parts.append(f"Esc {operation.value}")
        width = self.size.width - 2
        if _terminal_cell_width("  ".join(parts)) + (8 if data.get("pending_attachments") else 0) > width:
            parts = ["Tab" if part == "Tab 选择" else part for part in parts]
        if operation and _terminal_cell_width(" ".join(parts)) > width:
            remaining = width - _terminal_cell_width(" ".join(parts[1:])) - 1
            if remaining > 0:
                short = Text(parts[0])
                short.truncate(remaining, overflow="ellipsis")
                parts[0] = short.plain
            else:
                return parts[-1]
        if count := data.get("pending_attachments"):
            label = f"图片 {count}"
            if _terminal_cell_width("  ".join(parts + [label + " · F3 预览"])) <= width:
                label += " · F3 预览"
            if _terminal_cell_width(" ".join(parts + [label])) <= width:
                parts.append(label)
        if self._turn_started_at is not None and not data.get("pending_approval"):
            elapsed = int(monotonic() - self._turn_started_at)
            duration = f"{elapsed // 60}:{elapsed % 60:02d}"
            if _terminal_cell_width("  ".join(parts + [duration])) <= self.size.width - 2:
                parts.insert(1, duration)
        line = "  ".join(parts)
        return line if _terminal_cell_width(line) <= width else " ".join(parts)

    def _display_status_message(self) -> str:
        if not self._thinking:
            return self._status_message
        frame = THINKING_FRAMES[self._thinking_tick % len(THINKING_FRAMES)]
        return f"{_thinking_base_text(self._status_message)} {frame}"

    def _export_transcript(self, arg: str) -> Path:
        raw_path = arg.strip()
        if raw_path:
            path = Path(raw_path).expanduser()
            if not path.is_absolute():
                path = self.project_root / path
        else:
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = self.project_root / ".keygen" / "client-exports" / f"transcript-{timestamp}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = self._transcript_records.copy()
        # A locally expanded group may be clipped even with /details off.
        for call in self._tool_calls:
            if call.preview is not None and call.preview != call.full_detail:
                records[call.record_index] = ("tool", call.detail())
        path.write_text(_format_transcript_markdown(records), encoding="utf-8")
        return path

    def _write_last_assistant_message(self, arg: str) -> Path:
        text = ""
        for role, record_text in reversed(self._transcript_records):
            if role == "assistant" and record_text.strip():
                text = record_text
                break
        if not text:
            raise ValueError("当前没有可写入的 AI 回复。")
        raw_path = arg.strip()
        if raw_path:
            path = Path(raw_path).expanduser()
            if not path.is_absolute():
                path = self.project_root / path
        else:
            path = self.project_root / ".keygen" / "client-exports" / "last-assistant.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.rstrip() + "\n", encoding="utf-8")
        return path

    def _rerender_tool_blocks(self) -> None:
        for call in self._tool_calls:
            call.expanded = None
            self._update_tool_record(call)
        for block in self.query(ToolBlock):
            block.redisplay(self._show_tool_details)

    async def _close_client(self) -> None:
        self._client_closing = True
        self._interrupt_done.set()
        self._queue.clear()
        await self.backend.close()

    async def on_unmount(self) -> None:
        await self._close_client()

    async def action_quit(self) -> None:
        await self._close_client()
        self.exit()


def run_textual_client(project_root: Path, *, service: str = "default", thread_id: str = "default") -> None:
    app = AICTextualApp(
        AITerminalBackend(project_root, service=service, thread_id=thread_id),
        project_root=project_root,
    )
    app.run()


def _normalize_work_plan_items_for_ui(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    normalized: list[dict[str, str]] = []
    for raw_item in items[:12]:
        if not isinstance(raw_item, dict):
            continue
        title = _single_line_preview(str(raw_item.get("title") or raw_item.get("step") or ""), limit=120)
        status = str(raw_item.get("status") or "pending").strip()
        if not title or status not in {"pending", "in_progress", "completed"}:
            continue
        note = _single_line_preview(str(raw_item.get("note") or ""), limit=180)
        item = {"title": title, "status": status}
        if note:
            item["note"] = note
        normalized.append(item)
    return normalized


def _visible_work_plan_items(items: list[dict[str, str]]) -> list[dict[str, str]]:
    if len(items) <= 6:
        return list(items)
    visible: list[dict[str, str]] = []
    active_index = next((index for index, item in enumerate(items) if item.get("status") == "in_progress"), -1)
    if active_index >= 0:
        start = max(0, active_index - 1)
        end = min(len(items), active_index + 4)
        visible.extend(items[start:end])
    else:
        visible.extend([item for item in items if item.get("status") != "completed"][:5])
    if len(visible) < 6:
        for item in reversed(items):
            if item.get("status") == "completed" and item not in visible:
                visible.insert(0, item)
            if len(visible) >= 6:
                break
    return visible[:6]


def _prefix_lines(text: str, prefix: str) -> str:
    lines = str(text).splitlines() or [""]
    if len(lines) == 1:
        return prefix + lines[0]
    continuation = " " * _terminal_cell_width(prefix)
    return "\n".join((prefix if index == 0 else continuation) + line for index, line in enumerate(lines))


def _event_line(text: str, prefix: str, *, limit: int = MAX_COMPACT_EVENT_CHARS) -> str:
    return prefix + _single_line_preview(text, limit=limit)


def _render_diff_text(text: str) -> Text:
    rendered = Text()
    lines = str(text or "").splitlines()
    if not lines:
        return Text("diff")
    for index, line in enumerate(lines):
        if index:
            rendered.append("\n")
        style = ""
        if line.startswith("diff ") or line.startswith("index ") or line.startswith("@@"):
            style = "bold #d9c384"
        elif line.startswith("+++") or line.startswith("---"):
            style = "#b7c5d6"
        elif line.startswith("+"):
            style = "#8fd694"
        elif line.startswith("-"):
            style = "#ff9b9b"
        rendered.append(line, style=style)
    return rendered


def _thinking_base_text(text: str) -> str:
    stripped = str(text or "").strip()
    if not stripped:
        return "正在思考"
    return stripped.rstrip(".。…")


def _is_active_input_status(text: str) -> bool:
    value = str(text or "").strip()
    return value.startswith("已收到输入") or value.startswith("输入处理失败") or value.startswith("输入未被接收")


def _message_block_type(role: str) -> type[MessageBlock]:
    if role == "meta":
        return MetaBlock
    if role == "plan":
        return PlanProgressBlock
    if role == "file":
        return FileChangeBlock
    if role == "diff":
        return DiffBlock
    if role == "artifact":
        return ArtifactBlock
    if role == "activity":
        return ActivityBlock
    if role == "summary":
        return TurnSummaryBlock
    if role == "approval":
        return ApprovalBlock
    return MessageBlock


def _terminal_cell_width(text: str) -> int:
    total = 0
    for char in text:
        total += 2 if east_asian_width(char) in {"F", "W"} else 1
    return total


def _short_path(value: Any, project_root: Path) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        path = Path(text)
        if path.is_absolute():
            try:
                return str(path.relative_to(project_root))
            except ValueError:
                home = Path(os.path.expanduser("~"))
                try:
                    return "~/" + str(path.relative_to(home))
                except ValueError:
                    pass
        parts = path.parts
        if len(parts) > 4:
            return str(Path(*parts[-4:]))
        return str(path)
    except Exception:
        return text


def _format_client_status_snapshot(data: dict[str, Any], *, queued_count: int, busy: bool) -> str:
    if not isinstance(data, dict):
        data = {}
    context_state = data.get("context_state") if isinstance(data.get("context_state"), dict) else {}
    if data.get("pending_approval"):
        state = ["等待确认" if data.get("pending_approval_kind") == "active_wait" else "等待审批"]
    else:
        state = ["忙碌" if data.get("busy") or busy else "就绪"]
    if queued_count:
        state.append(f"排队 {queued_count} 条")
    if images := data.get("pending_attachments"):
        state.append(f"图片 {images} 张")
    lines = ["状态：" + " · ".join(state)]
    for key, label in (("thread_id", "会话"), ("service", "服务"), ("model", "模型")):
        if value := str(data.get(key) or "").strip():
            lines.append(f"  {label}  {value}")

    paths = (
        ("当前计划", context_state.get("current_plan_path")),
        ("调试目录", context_state.get("current_debug_workspace")),
        ("最近输出", context_state.get("latest_output_dir")),
    )
    if any(path for _, path in paths):
        lines.append("工作区")
        lines.extend(f"  {label}  {path}" for label, path in paths if path)

    window = data.get("context_window") or {}
    estimated = data.get("estimated_tokens")
    if window or estimated is not None:
        lines.append("上下文")
    if window:
        lines.append(
            f"  模型窗口  {window['model_context_token_limit']} token，最大输出 {window['max_output_tokens']}，"
            f"思考级别 {window['reasoning_effort'] or '服务默认'}"
        )
    recent = window.get("last_request")
    if recent:
        lines.append(
            f"  最近主请求估算  含预留 {recent['total_tokens']} token，系统 {recent['system_tokens']}，"
            f"工具 {recent['tool_tokens']}，历史 {recent['history_tokens']}，图片 {recent['image_tokens']}"
        )
    if estimated is not None:
        lines.append(f"  当前历史窗口估算  {estimated} token")
    last_error = str(data.get("last_error") or "").strip()
    if last_error:
        lines.append(f"最近错误  {_single_line_preview(last_error, limit=140)}")
    return "\n".join(lines)


def _format_tool_event(event: ClientEvent, *, show_details: bool) -> str:
    title = _tool_event_name(event)
    status = _tool_phase(event)
    summary = _tool_summary(event)
    phase_label = {
        "running": "运行中",
        "done": "完成",
        "failed": "失败",
    }.get(status, status)
    header = f"工具 {phase_label} {title}"
    if not show_details:
        if not summary:
            return header
        # Only the visible tool row is clipped. Keep the full event summary
        # for export, including errors that follow long output paths.
        return f"{header} {summary}"
    detail_lines = [header]
    if summary:
        detail_lines.extend(["", summary])
    arguments = event.data.get("arguments")
    if isinstance(arguments, dict) and arguments:
        detail_lines.extend(["", "参数:", _format_json_block(arguments)])
    result = event.data.get("result")
    if isinstance(result, dict) and result:
        detail_lines.extend(["", "结果:", _format_json_block(result)])
    return "\n".join(detail_lines)


def _format_file_change_event(event: ClientEvent) -> str:
    data = event.data
    label = {
        "created": "创建",
        "updated": "写入",
        "appended": "追加",
        "patched": "修改",
        "applied": "应用",
    }.get(str(data.get("action") or ""), "变更")
    path = data.get("relative_path") or data.get("path") or event.title or "<unknown>"
    parts = [f"文件 {label}", _short_path(path, Path.cwd())]
    if data.get("bytes") not in {None, ""}:
        parts.append(f"{data.get('bytes')} bytes")
    if data.get("detail"):
        parts.append(str(data.get("detail")))
    return " · ".join(str(part) for part in parts if str(part or "").strip())


def _format_diff_event(event: ClientEvent) -> str:
    data = event.data
    changed_files = data.get("changed_files") if isinstance(data.get("changed_files"), list) else []
    patch_path = data.get("patch_path") or event.title or ""
    parts = ["diff"]
    if patch_path:
        parts.append(_short_path(patch_path, Path.cwd()))
    if changed_files:
        parts.append("files=" + ", ".join(str(item) for item in changed_files[:6]))
        if len(changed_files) > 6:
            parts.append("...")
    if data.get("truncated"):
        parts.append("truncated")
    return " · ".join(parts)


def _format_artifact_event(event: ClientEvent) -> str:
    data = event.data
    label = {
        "output_dir": "输出目录",
        "patch": "补丁文件",
    }.get(str(data.get("artifact_type") or ""), "产物")
    parts = [label]
    if data.get("path"):
        parts.append(_short_path(data.get("path"), Path.cwd()))
    if data.get("status"):
        parts.append(f"status={data.get('status')}")
    if data.get("bytes") not in {None, ""}:
        parts.append(f"{data.get('bytes')} bytes")
    changed_files = data.get("changed_files") if isinstance(data.get("changed_files"), list) else []
    if changed_files:
        parts.append(f"files={len(changed_files)}")
    return " · ".join(str(part) for part in parts if str(part or "").strip())


def _format_activity_event(event: ClientEvent) -> str:
    text = str(event.text or "").strip()
    if not text:
        text = str(event.title or "").strip() or "活动"
    category = str(event.data.get("category") or "").strip()
    phase = str(event.data.get("phase") or "").strip()
    prefix = {
        "thinking": "思考",
        "plan": "计划",
        "tool": "工具",
        "search": "搜索",
        "file": "文件",
        "run": "运行",
        "context": "上下文",
        "review": "回顾",
    }.get(category, "")
    phase_label = {
        "start": "开始",
        "done": "完成",
        "failed": "失败",
        "next": "下一步",
    }.get(phase, "")
    parts = [part for part in (prefix, phase_label, text) if part]
    return " · ".join(parts) if parts else text


def _should_render_activity_event(event: ClientEvent) -> bool:
    source_kind = str(event.data.get("source_kind") or "").strip()
    if source_kind in {
        "tool_started",
        "tool_finished",
        "plan_progress",
        "file_changed",
        "diff",
        "artifact",
        "approval_requested",
        "error",
    }:
        return False
    category = str(event.data.get("category") or "").strip()
    if category in {"thinking", "tool", "run", "file", "review"}:
        return False
    return True


def _should_record_activity_event(event: ClientEvent) -> bool:
    if not _should_render_activity_event(event):
        return False
    category = str(event.data.get("category") or "").strip()
    return category in {"plan", "context"} or not category


def _format_turn_summary(summary: TurnSummary) -> str:
    lines = ["本轮结果"]
    if summary.tools_done or summary.tools_failed:
        parts = []
        if summary.tools_done:
            parts.append("完成 " + ", ".join(summary.tools_done[:8]))
        if summary.tools_failed:
            parts.append("失败 " + ", ".join(summary.tools_failed[:8]))
        lines.append("工具：" + "；".join(parts))
    elif summary.tools_started:
        lines.append("工具：" + ", ".join(summary.tools_started[:8]))
    if summary.files:
        lines.append("文件：" + _join_summary_items(summary.files))
    if summary.diffs:
        lines.append("Diff：" + _join_summary_items(summary.diffs))
    if summary.artifacts:
        lines.append("产物：" + _join_summary_items(summary.artifacts))
    if summary.plan_events:
        lines.append("Plan：" + _summarize_plan_events(summary.plan_events))
    if summary.activities:
        lines.append("进度：" + _summarize_activities(summary.activities))
    if summary.approvals:
        lines.append("等待确认：" + _join_summary_items(summary.approvals, limit=2))
    if summary.errors:
        lines.append("错误：" + _join_summary_items(summary.errors, limit=2))
    if summary.assistant_chars and len(lines) == 1:
        lines.append(f"回复：{summary.assistant_chars} 字符")
    next_step = _summary_next_step(summary)
    if next_step:
        lines.append("下一步：" + next_step)
    return "\n".join(lines)


def _join_summary_items(items: list[str], *, limit: int = 4) -> str:
    compacted = [_single_line_preview(item, limit=120) for item in items if str(item or "").strip()]
    visible = compacted[:limit]
    if len(compacted) > limit:
        visible.append(f"... 还有 {len(compacted) - limit} 项")
    return "；".join(visible)


def _summarize_plan_events(events: list[str]) -> str:
    if not events:
        return ""
    starts = sum(1 for event in events if "开始" in event and "步骤" in event)
    failures = [event for event in events if "失败" in event or "运行错误" in event]
    waits = [event for event in events if "等待" in event]
    finished = [event for event in events if "plan 结束" in event]
    parts = []
    if waits:
        if starts:
            parts.append(f"最近步骤进度 {starts} 条")
        parts.append(_single_line_preview(waits[-1], limit=100))
    if failures:
        if starts and not waits:
            parts.append(f"最近步骤进度 {starts} 条")
        parts.append(_single_line_preview(failures[-1], limit=100))
    elif finished:
        parts.append(_single_line_preview(finished[-1], limit=80))
    elif starts and not waits:
        parts.append(f"最近步骤进度 {starts} 条")
    if not parts:
        parts.append(_single_line_preview(events[-1], limit=100))
    return "；".join(parts)


def _summarize_activities(activities: list[str]) -> str:
    compacted = [_single_line_preview(item, limit=80) for item in activities if str(item or "").strip()]
    if not compacted:
        return ""
    if len(compacted) <= 3:
        return "；".join(compacted)
    return "；".join(compacted[:2] + [f"... 还有 {len(compacted) - 2} 项"])


def _summary_next_step(summary: TurnSummary) -> str:
    if summary.errors or summary.approvals:
        return ""
    if summary.tools_failed:
        return "查看失败工具结果，决定是否调试或让用户补充信息。"
    if summary.diffs or summary.files:
        return "检查变更内容，必要时运行校验。"
    if summary.plan_events:
        real_plan_progress = any(
            "步骤" in event
            or "plan 开始" in event
            or "plan 结束" in event
            or "等待" in event
            or "失败" in event
            or "运行错误" in event
            for event in summary.plan_events
        )
        if not real_plan_progress and summary.activities:
            return "按可见计划继续推进。"
        if any("失败" in event or "运行错误" in event for event in summary.plan_events):
            return "查看运行日志和失败页面状态，定位后再修复 plan。"
        if any("等待" in event for event in summary.plan_events):
            return "等待你在当前 Playwright 浏览器窗口完成确认。"
        if any("plan 结束" in event for event in summary.plan_events):
            return "查看输出产物并做验收总结。"
        return "继续观察 plan 运行进度。"
    if summary.activities:
        return "按可见计划继续推进。"
    if summary.tools_done:
        return "根据工具结果继续分析或执行下一步。"
    if summary.artifacts:
        return "查看产物并确认是否满足目标。"
    return ""


def _append_unique(items: list[str], value: str) -> None:
    text = str(value or "").strip()
    if text and text not in items:
        items.append(text)


def _append_limited(items: list[str], value: str, *, limit: int) -> None:
    text = str(value or "").strip()
    if text and len(items) < limit:
        items.append(text)


def _tool_event_name(event: ClientEvent) -> str:
    raw = event.data.get("tool_name") or event.title or "tool"
    return str(raw)


def _tool_summary(event: ClientEvent) -> str:
    text = event.text.strip()
    return text


def _tool_phase(event: ClientEvent) -> str:
    if event.kind == "tool_started":
        return "running"
    phase = str(event.data.get("phase") or "").strip().lower()
    if phase in {"done", "failed"}:
        return phase
    ok = event.data.get("ok")
    return "done" if ok is not False else "failed"


def _format_json_block(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _is_approval_command(text: str) -> bool:
    words = text.split(maxsplit=1)
    return bool(words) and words[0].lower() in {"/approve", "/reject"}


def _format_approval_text(text: str, *, approval_kind: str = "", wait_type: str = "") -> str:
    body = str(text or "").strip()
    if body.startswith(("[人工确认]", "[运行后检查]")):
        body = _strip_bracketed_label(body)
    title = "需要你确认"
    if not body:
        return title
    extra = _approval_guidance(body, approval_kind=approval_kind, wait_type=wait_type)
    if extra:
        return f"{title}\n{body}\n\n{extra}"
    return f"{title}\n{body}"


def _format_error_text(text: str) -> str:
    body = str(text or "").strip()
    if body.startswith("错误："):
        body = body[len("错误：") :].strip()
    return "error\n" + body if body else "error"


def _format_interruption_text(
    text: str | None,
    *,
    queued_count: int,
    intervention_text: str,
) -> str:
    base = str(text or "").strip() or "已中断当前任务。"
    if not intervention_text:
        return base
    preview = _single_line_preview(intervention_text, limit=80)
    return f"{base}\n已介入排队消息 {queued_count} 条，下一轮优先处理：{preview}"


def _single_line_preview(text: str, *, limit: int) -> str:
    preview = " ".join(str(text or "").split())
    if len(preview) <= limit:
        return preview
    return preview[: max(0, limit - 3)].rstrip() + "..."


def _strip_bracketed_label(text: str) -> str:
    if not text.startswith("[") or "]" not in text:
        return text
    _, _, rest = text.partition("]")
    return rest.strip()


def _is_single_line_slash_input(text: str) -> bool:
    stripped = str(text).strip()
    return stripped.startswith("/") and "\n" not in stripped


def _is_command_input(text: str) -> bool:
    return str(text).lstrip().startswith("/")


def _is_busy_direct_command(text: str) -> bool:
    stripped = str(text or "").strip()
    return stripped in {"/plan", "/status"}


def _is_palette_input(text: str) -> bool:
    raw = str(text)
    return raw.startswith("/") and "\n" not in raw and " " not in raw and "\t" not in raw


def _palette_move_direction(event: Any) -> str | None:
    key = str(getattr(event, "key", "")).lower()
    aliases = {str(alias).lower() for alias in getattr(event, "aliases", []) or []}
    if key in {"up", "cursor_up"} or {"up", "cursor_up"} & aliases:
        return "up"
    if key in {"down", "cursor_down"} or {"down", "cursor_down"} & aliases:
        return "down"
    return None


def _is_newline_key_event(event: Any) -> bool:
    key = str(getattr(event, "key", "")).lower()
    aliases = {str(alias).lower() for alias in getattr(event, "aliases", []) or []}
    newline_keys = {"newline", "shift+enter", "alt+enter", "option+enter", "meta+enter"}
    return key in newline_keys or bool(newline_keys & aliases)


def _parse_local_command(text: str) -> tuple[str | None, str]:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None, ""
    command, _, arg = stripped[1:].partition(" ")
    normalized = command.lower()
    if normalized in {"check", "help", "clear", "copy-last", "details", "exit", "export", "plan", "status"}:
        return normalized, arg.strip()
    return None, ""


GROUPABLE_TRANSCRIPT_ROLES = frozenset(
    {"activity", "approval", "artifact", "diff", "error", "file", "meta", "plan", "summary", "tool"}
)


def _format_transcript_markdown(records: list[tuple[str, str]]) -> str:
    lines = ["# AI Client Transcript", ""]
    index = 0
    while index < len(records):
        role, text = records[index]
        title = {
            "user": "User",
            "assistant": "Assistant",
            "tool": "Tool",
            "plan": "Plan",
            "file": "File",
            "diff": "Diff",
            "artifact": "Artifact",
            "summary": "Summary",
            "error": "Error",
        }.get(role, role.title())
        if role in GROUPABLE_TRANSCRIPT_ROLES:
            group = [text.rstrip()]
            index += 1
            while index < len(records) and records[index][0] == role:
                group.append(records[index][1].rstrip())
                index += 1
            body = "\n".join(item for item in group if item)
            lines.extend([f"## {title}", "", body, ""])
            continue
        lines.extend([f"## {title}", "", text.rstrip(), ""])
        index += 1
    return "\n".join(lines).rstrip() + "\n"


def _approval_guidance(body: str, *, approval_kind: str, wait_type: str) -> str:
    if approval_kind == "tool_approval":
        if "/approve" in body or "/reject" in body:
            return ""
        return "输入 /approve 批准整批请求，或输入 /reject <原因> 拒绝整批请求。"
    if (
        "直接回复" in body
        or "回复“继续”" in body
        or "回复\"继续\"" in body
        or "输入“继续”" in body
        or "输入\"继续\"" in body
        or "输入“停止”" in body
        or "输入\"停止\"" in body
        or "要停止就输入“停止”" in body
        or "要停止就输入\"停止\"" in body
    ):
        return ""
    if not approval_kind and ("/approve" in body or "/reject" in body):
        return ""
    if wait_type == "post_run_inspection":
        return "请检查当前 Playwright 浏览器窗口和运行产物，确认通过后输入“继续”，要停止请输入“停止”。"
    if wait_type == "manual_confirm":
        return "请在当前已经打开的 Playwright 浏览器窗口完成操作。完成后回到这里输入“继续”；要停止就输入“停止”。"
    return "可以直接回复“继续”或“停止”。"


def _resolves_pending_approval(text: str | None) -> bool:
    value = str(text or "").strip()
    if not value:
        return False
    return any(
        signal in value
        for signal in (
            "人工确认已继续",
            "运行后检查已继续",
            "确认：已理解为继续。",
            "确认输入：",
        )
    )


def _clamp_index(index: int, length: int) -> int:
    if length <= 0:
        return 0
    return max(0, min(index, length - 1))


def _event_debug_payload(event: Any | None) -> dict[str, Any]:
    if event is None:
        return {}
    character = getattr(event, "character", None)
    event_text = getattr(event, "text", None)
    return {
        "class": event.__class__.__name__,
        "key": getattr(event, "key", None),
        "aliases": list(getattr(event, "aliases", []) or []),
        "character": _text_debug_payload(character),
        "text": _text_debug_payload(event_text),
    }


def _text_debug_payload(text: Any) -> dict[str, Any]:
    if text is None:
        return {"present": False}
    value = str(text)
    line_count = value.count("\n") + 1 if value else 0
    return {
        "present": True,
        "length": len(value),
        "lines": line_count,
        "sha256_12": hashlib.sha256(value.encode("utf-8")).hexdigest()[:12],
    }


def _json_safe_debug_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe_debug_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe_debug_payload(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _move_composer_cursor_to_end(composer: Composer) -> None:
    line = composer.text.split("\n")[-1]
    row = composer.text.count("\n")
    location = (row, len(line))
    composer.selection = composer.selection.__class__(location, location)


def _insert_attachment_placeholders(composer: Composer, placeholders: list[str]) -> None:
    prefix = " ".join(placeholders)
    if not prefix:
        return
    insert_text = _spaced_insert_text(composer.text, composer.selection.end, prefix)
    result = composer.insert(insert_text)
    composer.move_cursor(result.end_location)


def _spaced_insert_text(text: str, location: tuple[int, int], insert: str) -> str:
    lines = text.split("\n")
    row, column = location
    line = lines[row] if 0 <= row < len(lines) else ""
    before_char = line[column - 1] if column > 0 and column <= len(line) else ""
    after_char = line[column] if 0 <= column < len(line) else ""
    leading = "" if not before_char or before_char.isspace() else " "
    trailing = "" if after_char and after_char.isspace() else " "
    return f"{leading}{insert}{trailing}"
