"""On-demand local completion for the image command. No path is submitted here."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static

from ai_automate_contro.support.paths import path_from_text


_MAX_ROWS = 128


def _image_candidates(root: Path, value: str) -> list[str]:
    from ai_automate_contro.ai.image_attachments import image_mime_type

    split = max(value.rfind("/"), value.rfind("\\")) + 1
    prefix, leaf = value[:split], value[split:].casefold()
    folder = root / path_from_text(prefix or ".")
    separator = prefix[-1:] or os.sep
    rows = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.casefold().startswith(leaf) or "\n" in entry.name or "\r" in entry.name:
                continue
            if entry.is_dir():
                rows.append(entry.name + separator)
            elif entry.is_file():
                try:
                    image_mime_type(Path(entry.name))
                except ValueError:
                    continue
                rows.append(entry.name)
            if len(rows) > _MAX_ROWS:
                break
    return sorted(rows, key=str.casefold)


class ImagePathPanel(ModalScreen[str]):
    DEFAULT_CSS = """
    ImagePathPanel { align: center middle; background: #101214 75%; }
    ImagePathPanel > Vertical { width: 96%; max-width: 90; height: 85%; max-height: 16;
        background: #1a1d20; padding: 0 1; }
    ImagePathPanel OptionList { border: none; background: transparent; height: 1fr; padding: 0; }
    ImagePathPanel OptionList > .option-list--option-highlighted { background: #31465b; color: white; }
    ImagePathPanel Static { height: auto; max-height: 3; color: #b9c7d6; }
    """
    BINDINGS = [Binding("escape", "dismiss", priority=True)]

    def __init__(self, root: Path, value: str) -> None:
        super().__init__()
        self.root = root
        self.value = value.lstrip()
        self.quote = self.value[:1] if self.value.startswith(("'", '"')) else ""
        if self.quote:
            self.value = self.value[1:].removesuffix(self.quote)
        split = max(self.value.rfind("/"), self.value.rfind("\\")) + 1
        self.prefix = self.value[:split]
        self.rows: list[str] = []
        self.hint = Static("正在读取目录…", markup=False)
        self.options = OptionList(markup=False, compact=True)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield self.hint
            yield self.options
            yield Static("Enter 填入  Esc 返回  PgUp/Dn")

    def on_mount(self) -> None:
        self.run_worker(self._load())

    async def _load(self) -> None:
        try:
            rows = await asyncio.to_thread(_image_candidates, self.root, self.value)
        except (OSError, ValueError) as error:
            self.hint.update(str(error))
            return
        if not self.is_current:
            return
        self.rows = rows[:_MAX_ROWS]
        if not rows:
            self.hint.update("没有匹配的图片或目录")
        elif len(rows) == 1:
            self._choose(rows[0])
        else:
            self.hint.update("图片路径  " + (self.prefix or ".") + (
                f"  仅显示 {_MAX_ROWS} 项，请细化前缀" if len(rows) > _MAX_ROWS else ""
            ))
            self.options.add_options(Text(row, no_wrap=True, overflow="ellipsis") for row in self.rows)
            self.options.highlighted = 0

    def _choose(self, row: str) -> None:
        self.dismiss(self.quote + self.prefix + row + self.quote)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self.is_current:
            self._choose(self.rows[event.option_index])
