"""Search the current prompt history or command catalog without editing the draft."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static

from ai_automate_contro.client.commands import ClientCommandSpec


class _SearchResults(OptionList):
    def on_resize(self) -> None:
        # Selecting a command with a longer description shrinks the list.
        self.scroll_to_highlight()


class SearchPanel(ModalScreen[ClientCommandSpec | str]):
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

    def __init__(self, entries: list[ClientCommandSpec] | tuple[str, ...]) -> None:
        super().__init__()
        self.history = isinstance(entries, tuple)
        self.contextual = any(isinstance(item, ClientCommandSpec) and item.scope == "approval" for item in entries)
        self.entries = entries
        self.matches: list[ClientCommandSpec | str] = []
        self.options = _SearchResults(markup=False, compact=True)
        self.usage = Static("", classes="usage", markup=False)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Input(placeholder="搜索当前会话输入" if self.history else "搜索命令或说明", compact=True)
            yield self.options
            yield self.usage
            yield Static("Enter 填入  Esc 返回  PgUp/Dn", classes="keys")

    def on_mount(self) -> None:
        self._filter("")

    def on_input_changed(self, event: Input.Changed) -> None:
        self._filter(event.value.strip().casefold())

    def _filter(self, query: str) -> None:
        self.matches = []
        rows = []
        for item in self.entries:
            label = item if isinstance(item, str) else f"{item.slash:<12} {item.description}"
            if query and query not in label.casefold():
                continue
            self.matches.append(item)
            rows.append(Text(label[:240].replace("\n", " "), no_wrap=True, overflow="ellipsis"))
        self.options.clear_options().add_options(rows)
        self.options.highlighted = 0 if rows else None
        self._preview()

    def _preview(self) -> None:
        index = self.options.highlighted
        if index is None:
            self.usage.update("没有匹配项" if self.entries else "本会话还没有输入记录")
            return
        item = self.matches[index]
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
