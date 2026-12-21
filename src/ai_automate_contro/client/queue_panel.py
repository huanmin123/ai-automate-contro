"""Inspect queued input without pausing the active turn or replacing its draft."""

from __future__ import annotations

import re

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static, TextArea


class QueuedPrompt(str):
    """Each editable submission has its own identity, even for identical text."""

    @staticmethod
    def accepts(text: str) -> bool:
        return bool(text.strip()) and not text.lstrip().startswith("/") and not re.search(
            r"\[(?:图片|Image) #\d+\]", text,
        )


class QueuePanel(ModalScreen[None]):
    DEFAULT_CSS = """
    QueuePanel { align: center middle; background: #101214 75%; }
    QueuePanel > Vertical { width: 96%; max-width: 90; height: 85%; max-height: 22;
        background: #1a1d20; padding: 0 1; }
    QueuePanel OptionList, QueuePanel TextArea { height: 1fr; padding: 0; border: none; }
    QueuePanel OptionList { background: transparent; }
    QueuePanel OptionList > .option-list--option-highlighted { background: #31465b; color: white; }
    QueuePanel TextArea { background: #2d3035; }
    QueuePanel Static { height: auto; max-height: 2; color: #b9c7d6; }
    """
    BINDINGS = [
        Binding("escape", "dismiss", priority=True),
        Binding("ctrl+s", "save", priority=True),
        Binding("delete", "withdraw"),
    ]

    def __init__(self, messages: list[str]) -> None:
        super().__init__()
        self.messages = messages
        self.title_line = Static(f"待处理 {len(messages)} 条 · 队列继续发送")
        self.hint = Static("Enter 编辑  Delete 撤回  Esc 返回")
        self.options = OptionList(markup=False, compact=True)
        self.editor = TextArea(compact=True, highlight_cursor_line=False)
        self.editor.display = False
        self.editing: QueuedPrompt | None = None

    def compose(self) -> ComposeResult:
        with Vertical():
            yield self.title_line
            yield self.options
            yield self.editor
            yield self.hint

    def on_mount(self) -> None:
        for index, message in enumerate(self.messages, 1):
            flag = "" if self.app.can_edit_queued(message) else "只读 · "
            label = " ".join(message[:240].splitlines())
            self.options.add_option(Text(f"{index}. {flag}{label}", no_wrap=True, overflow="ellipsis"))
        self.options.highlighted = 0

    def queue_changed(self) -> None:
        # Keep a stale editor visible so its unsaved contents can be copied.
        if self.editing is not None:
            if not self.app.can_edit_queued(self.editing):
                self.hint.update("已出队或不可编辑，修改未保存。可复制后 Esc 返回")
        else:
            self.hint.update("队列已变化，Esc 返回后重新查看")

    def _selected(self) -> QueuedPrompt | None:
        index = self.options.highlighted
        if index is None or self.editing is not None:
            return None
        message = self.messages[index]
        if not self.app.can_edit_queued(message):
            self.hint.update("该项只读或已出队，Esc 返回")
            return None
        return message

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if not self.is_current or event.option_index != self.options.highlighted:
            return
        message = self._selected()
        if message is None:
            return
        self.editing = message
        self.title_line.update("编辑待发消息 · 已暂停出队")
        self.options.display = False
        self.editor.load_text(str(message))
        self.editor.move_cursor(self.editor.document.end)
        self.editor.display = True
        self.editor.focus()
        self.hint.update("Ctrl+S 保存  Esc 保留原文并继续")

    def action_save(self) -> None:
        if self.editing is None:
            return
        text = self.editor.text
        if not QueuedPrompt.accepts(text):
            self.hint.update("请输入非空普通消息，不含命令或图片占位")
            return
        if self.app.change_queued(self.editing, text):
            self.dismiss()
        else:
            self.queue_changed()

    def action_withdraw(self) -> None:
        message = self._selected()
        if message is not None and self.app.change_queued(message, None):
            self.dismiss()
