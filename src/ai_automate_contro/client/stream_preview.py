"""Incremental preview for one reply. Final formatting always uses the whole source."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from textual.content import Content
from textual.css.styles import RulesMap
from textual.strip import Strip
from textual.style import Style
from textual.visual import RenderOptions, RichVisual, Visual
from textual.widget import Widget

if TYPE_CHECKING:
    from ai_automate_contro.client.assistant_markdown import Markdown


_FENCE = re.compile(r" {0,3}(\x60{3,}|~{3,})(.*)")


def render_markdown(text: str) -> Markdown:
    # The welcome screen and the plain streaming tail need no Markdown parser.
    from ai_automate_contro.client.assistant_markdown import Markdown

    return Markdown(text, hyperlinks=False)


class StreamPreview(Visual):
    """Freeze complete paragraphs at the current width and reflow only the tail."""

    def __init__(self, owner: Widget) -> None:
        self._owner = owner
        self._source = ""
        self._scanned = self._committed = 0
        self._fence = ""
        self._shape: tuple[int, Style] | None = None
        self._stable: list[Strip] = []
        self._painted = 0
        self._literal: list[Strip] = []
        self._literal_end = 0
        self._tail: list[Strip] | None = None

    def __str__(self) -> str:
        return self._source

    def advance(self, source: str) -> None:
        offset = len(self._source)
        self._source = source
        self._tail = None
        # A blank line in a fenced example is not a Markdown block boundary.
        while (end := source.find("\n", offset)) >= 0:
            offset = end + 1
            line = source[self._scanned:end]
            self._scanned = end + 1
            match = _FENCE.match(line)
            if match:
                marker, suffix = match.groups()
                if not self._fence:
                    self._fence = marker
                elif marker.startswith(self._fence) and not suffix.strip():
                    self._fence = ""
                    # A closing fence ends the block even without a blank line.
                    self._committed = self._scanned
            elif not self._fence and not line.strip():
                self._committed = self._scanned

    def _layout(self, width: int, style: Style) -> None:
        if self._shape != (width, style):
            self._shape = (width, style)
            self._stable.clear()
            self._painted = 0
            self._literal.clear()
            self._literal_end = 0
            self._tail = None
        if self._painted < self._committed:
            body = self._source[self._painted:self._committed].rstrip("\r\n")
            if body:
                paragraph = RichVisual(self._owner, render_markdown(body))
                self._stable.extend(Visual.to_strips(self._owner, paragraph, width, None, style))
                self._stable.append(Strip.blank(width, style.rich_style))
            self._painted = self._committed
            self._literal.clear()
            self._literal_end = self._committed
        # Unclosed fences and long lists can span many updates. Even here,
        # existing complete lines need no further wrapping until commit.
        if self._literal_end < self._scanned:
            lines = self._source[self._literal_end:self._scanned - 1]
            self._literal.extend(Visual.to_strips(
                self._owner, Content(lines), width, None, style, apply_selection=False,
            ))
            self._literal_end = self._scanned
        if self._tail is None:
            tail = self._source[self._scanned:]
            self._tail = (
                Visual.to_strips(self._owner, Content(tail), width, None, style, apply_selection=False)
                if tail else []
            )

    def get_optimal_width(self, rules: RulesMap, container_width: int) -> int:
        return container_width

    def get_height(self, rules: RulesMap, width: int) -> int:
        self._layout(width, self._owner.visual_style)
        return len(self._stable) + len(self._literal) + len(self._tail or ())

    def render_strips(
        self, width: int, height: int | None, style: Style, options: RenderOptions,
    ) -> list[Strip]:
        self._layout(width, style)
        return [*self._stable, *self._literal, *(self._tail or [])]
