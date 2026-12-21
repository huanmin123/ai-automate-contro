"""Session-local navigation of submitted prompts, separate from TextArea undo."""

from __future__ import annotations

import re
from collections import deque


class PromptHistory:
    def __init__(self) -> None:
        self._entries: deque[str] = deque(maxlen=100)
        self._index = -1
        self._draft: tuple[str, tuple[int, int]] | None = None

    def snapshot(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def reset_navigation(self) -> None:
        self._index = -1
        self._draft = None

    def clear(self) -> None:
        self.reset_navigation()
        self._entries.clear()

    def remember(self, text: str) -> None:
        self.reset_navigation()
        if not text.strip() or text.lstrip().startswith("/") or re.search(r"\[(?:图片|Image) #\d+\]", text):
            return
        if not self._entries or self._entries[0] != text:
            self._entries.appendleft(text)

    def navigate(self, direction: int, text: str, cursor: tuple[int, int]) -> tuple[str, tuple[int, int]] | None:
        """Move by -1 for Up or +1 for Down, restoring the draft at the newest edge."""
        if self._index >= 0 and text != self._entries[self._index]:
            # An edited recall becomes the new draft instead of disappearing on Down.
            self.reset_navigation()
        target = self._index - direction
        if target == -1:
            draft = self._draft
            self.reset_navigation()
            return draft
        if not 0 <= target < len(self._entries):
            return None
        if self._index == -1:
            self._draft = text, cursor
        self._index = target
        entry = self._entries[target]
        lines = entry.split("\n")
        return entry, (len(lines) - 1, len(lines[-1]))
