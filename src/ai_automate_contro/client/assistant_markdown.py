"""Render assistant tables at the current terminal width without losing cells."""

from __future__ import annotations

from typing import Any

from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Markdown as RichMarkdown, TableElement
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text


class _ResponsiveCode(CodeBlock):
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for block in super().__rich_console__(console, options):
            if isinstance(block, Syntax) and options.max_width <= 60:
                block.padding = (0, 1)
            yield block


class _ResponsiveTable(TableElement):
    def _needs_pairs(self, width: int, columns: int) -> bool:
        if width < 9 * columns:
            return True
        if columns > 1 and self.body:
            for row in self.body.rows:
                sizes = [cell.content.cell_len for cell in row.cells]
                if max(sizes, default=0) * 2 > width and sum(sizes) + 2 * columns > width:
                    return True
        return False

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        headings = self.header.row.cells if self.header and self.header.row else []
        # A narrow grid leaves only a few glyphs per column. Pair each value
        # with its heading instead, keeping inline styles and the original order.
        if headings and self._needs_pairs(options.max_width, len(headings)):
            rows = self.body.rows if self.body else []
            if not rows:
                for heading in headings:
                    yield heading.content
            for index, row in enumerate(rows):
                if index:
                    yield Text("")
                for heading, cell in zip(headings, row.cells):
                    line = heading.content.copy()
                    line.stylize("markdown.table.header")
                    if line and cell.content:
                        line.append("  ")
                    line.append_text(cell.content)
                    yield line
            return

        for table in super().__rich_console__(console, options):
            if isinstance(table, Table):
                for column in table.columns:
                    column.overflow = "fold"
            yield table


class Markdown(RichMarkdown):
    elements = {
        **RichMarkdown.elements,
        "table_open": _ResponsiveTable,
        "fence": _ResponsiveCode,
        "code_block": _ResponsiveCode,
    }

    def __init__(self, markup: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(markup, *args, **kwargs)
        # Keep the same lines as the streaming preview without rewriting the source.
        for token in self.parsed:
            if token.type == "inline":
                for child in token.children or ():
                    if child.type == "softbreak":
                        child.type = "hardbreak"
