"""Search the current prompt history or command catalog without editing the draft."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from itertools import islice
from typing import NamedTuple

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.geometry import Region
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static

from ai_automate_contro.client.commands import ClientCommandSpec


class _SearchInput(Input):
    @property
    def _cursor_offset(self) -> int:
        # Textual adds a padding cell at end-of-input. The IME belongs at
        # the insertion point itself, including when the line fills the field.
        return self._position_to_cell(self.cursor_position)

    def on_resize(self) -> None:
        self.call_after_refresh(self._reveal_cursor)

    def _reveal_cursor(self) -> None:
        if self.is_attached and self.app.screen.focused is self:
            self.scroll_to_region(
                Region(self._cursor_offset, 0, 1, 1), force=True, animate=False, immediate=True,
            )
            self.app.cursor_position = self.cursor_screen_offset
            self.refresh()

    def watch_scroll_x(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_x(old_value, new_value)
        # Input updates the terminal position before scrolling the selection.
        if self.is_attached and self.app.screen.focused is self:
            self.app.cursor_position = self.cursor_screen_offset


class _SearchResults(OptionList):
    def on_resize(self) -> None:
        # Selecting a command with a longer description shrinks the list.
        self.scroll_to_highlight()


class MessageHit(NamedTuple):
    ordinal: int
    preview: str


class SearchPanel(ModalScreen[ClientCommandSpec | str | MessageHit]):
    DEFAULT_CSS = """
    SearchPanel { align: center middle; background: #101214 75%; }
    SearchPanel > Vertical { width: 96%; max-width: 90; height: 95%; max-height: 24;
        background: #1a1d20; padding: 0 1; }
    SearchPanel Input { border: none; background: #2d3035; height: 1; padding: 0 1; }
    SearchPanel OptionList { text-wrap: nowrap; text-overflow: ellipsis; border: none; background: transparent; height: 1fr; padding: 0; }
    SearchPanel OptionList > .option-list--option-highlighted { background: #31465b; color: white; }
    SearchPanel .usage { height: auto; max-height: 5; color: #b9c7d6; }
    SearchPanel .keys { height: 1; text-wrap: nowrap; color: #b8b2a7; }
    """
    BINDINGS = [
        Binding("escape", "dismiss", priority=True),
        *(Binding(key, f"move('{action}')", priority=True) for key, action in (
            ("up", "cursor_up"), ("down", "cursor_down"),
            ("pageup", "page_up"), ("pagedown", "page_down"),
        )),
    ]

    def __init__(
        self, entries: list[ClientCommandSpec] | tuple[str, ...], *,
        find: Callable[[str], Iterator[MessageHit]] | None = None,
    ) -> None:
        super().__init__()
        self.find = find
        self._remaining: Iterator[MessageHit] = iter(())
        self.history = isinstance(entries, tuple)
        self.contextual = any(isinstance(item, ClientCommandSpec) and item.scope == "approval" for item in entries)
        self.entries = entries
        self.matches: list[ClientCommandSpec | str | MessageHit] = []
        self.options = _SearchResults(markup=False, compact=True)
        self.usage = Static("", classes="usage", markup=False)

    def compose(self) -> ComposeResult:
        with Vertical():
            placeholder = "搜索当前会话输入" if self.history else "搜索命令或说明"
            yield _SearchInput(placeholder="搜索用户消息和助手回复" if self.find else placeholder, compact=True)
            yield self.options
            yield self.usage
            action = "跳转" if self.find else "填入"
            yield Static(f"Enter {action}  Esc 返回  PgUp/Dn", classes="keys")

    def on_mount(self) -> None:
        self._filter("")

    def on_input_changed(self, event: Input.Changed) -> None:
        self._filter(event.value.strip().casefold())

    def _filter(self, query: str) -> None:
        self.matches = []
        rows = []
        if self.find:
            self._remaining = self.find(query)
            rows.extend(self._next_rows())
        for item in self.entries:
            label = item if isinstance(item, str) else f"{item.slash:<12} {item.description}"
            if query and query not in label.casefold():
                continue
            self.matches.append(item)
            rows.append(Text(label[:240].replace("\n", " "), no_wrap=True, overflow="ellipsis"))
        self.options.clear_options().add_options(rows)
        self.options.highlighted = 0 if rows else None
        self._preview()

    def _next_rows(self) -> list[Text]:
        hits = list(islice(self._remaining, 50))
        self.matches.extend(hits)
        return [Text(hit.preview, no_wrap=True, overflow="ellipsis") for hit in hits]

    def _preview(self) -> None:
        index = self.options.highlighted
        if index is None:
            self.usage.update("没有匹配项" if self.entries or self.find else "本会话还没有输入记录")
            return
        item = self.matches[index]
        if isinstance(item, MessageHit):
            if index + 20 >= len(self.matches) and (rows := self._next_rows()):
                self.options.add_options(rows)
            self.usage.update(item.preview)
        else:
            self.usage.update(item[:240] if isinstance(item, str) else item.description)

    def on_option_list_option_highlighted(self) -> None:
        self._preview()

    def action_move(self, action: str) -> None:
        getattr(self.options, f"action_{action}")()

    def on_input_submitted(self) -> None:
        self.options.action_select()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self.is_current and event.option_index == self.options.highlighted:
            self.dismiss(self.matches[event.option_index])
