"""Expose formatted reply rows to Textual's native mouse selection."""

from __future__ import annotations

from rich.cells import cell_len
from rich.text import Text
from textual.content import Content
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import Static

from ai_automate_contro.client.stream_preview import StreamPreview


def _formatted(content: object) -> bool:
    if isinstance(content, StreamPreview):
        return True
    if isinstance(content, (Text, Content, str)):
        return False
    from rich.markdown import Markdown

    return isinstance(content, Markdown)


class SelectableMessage(Static):
    def render_line(self, y: int) -> Strip:
        line = super().render_line(y)
        # Plain Content already provides source offsets and highlighting.
        if not _formatted(self.content):
            return line
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(y)) is not None:
            start, end = span
            text = line.text
            left = cell_len(text[:start])
            right = line.cell_length if end < 0 else cell_len(text[:end])
            if right > left:
                line = Strip.join((
                    line.crop(0, left),
                    line.crop(left, right).apply_style(self.selection_style),
                    line.crop(right),
                ))
        return line.apply_offsets(0, y)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        if not _formatted(self.content):
            return super().get_selection(selection)
        # Use rendered rows rather than Markdown source, whose delimiters
        # and soft wrapping do not correspond to the selected columns.
        first = selection.start.y if selection.start else 0
        end = selection.end.y + 1 if selection.end else self.size.height
        rows = []
        for y in range(first, min(end, self.size.height)):
            span = selection.get_span(y)
            if span is not None:
                start, stop = span
                row = super().render_line(y).text.rstrip()
                rows.append(row[start:] if stop < 0 else row[start:stop])
        return "\n".join(rows), "\n"
