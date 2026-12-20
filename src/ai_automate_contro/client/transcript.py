from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from functools import lru_cache
from typing import TYPE_CHECKING

from textual.containers import VerticalGroup, VerticalScroll
from textual.events import Resize
from textual.widgets import Static

from ai_automate_contro.client.stream_preview import render_markdown

if TYPE_CHECKING:
    from ai_automate_contro.client.textual_app import MessageBlock


# Keep distant jumps cheap: each restored neighbor requires a full layout.
PAGE_SIZE = 8


class ReturnToLatest(Static):
    """A single quiet row while reading older messages."""

    DEFAULT_CSS = """
    ReturnToLatest {
        height: 1;
        color: #92c9ef;
        text-align: center;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    ReturnToLatest:hover { background: #233544; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.display = False
        self.unread = False

    def sync(self, reading: bool, *, incoming: bool = False) -> None:
        unread = reading and (self.unread or incoming)
        if self.display == reading and self.unread == unread:
            return
        self.unread = unread
        if reading:
            self.update(("有新消息 · " if unread else "") + "↓ 返回最新  Alt+End")
        if self.display != reading:
            self.display = reading
            self.app._sync_composer_height()

    def on_click(self) -> None:
        self.app.action_follow_output()


class Transcript(VerticalScroll):
    """Keep the viewport, a page on either side, and the writable tail mounted."""

    def __init__(self, *, id: str) -> None:
        super().__init__(id=id)
        self.latest = ReturnToLatest()
        # Reuse parsed tokens on nearby revisits, never widgets or terminal-width-dependent rows.
        self.markdown = lru_cache(maxsize=64)(render_markdown)
        self._pages: dict[int, VerticalGroup] = {}
        self._archived: dict[int, list[Callable[[], MessageBlock]]] = {}
        # Cumulative row offsets. Offscreen pages retain their last measured height
        # until they are restored at the current terminal width.
        self._ends: list[int] = []
        self._window_pending = False
        self._jump: tuple[int, int] | None = None
        self._reading: tuple[MessageBlock, int, int] | None = None

    def turn_page(self, down: bool) -> None:
        if not self.max_scroll_y:
            return
        rows = max(1, self.scrollable_content_region.height)
        if down:
            # Reclaim the return row when the next page reaches the bottom.
            if self.max_scroll_y - self.scroll_y <= rows + self.latest.region.height:
                self.scroll_end(animate=False)
            else:
                self.scroll_page_down(animate=False)
        else:
            # Leave room for the return row so the first page skips no lines.
            distance = max(1, rows - int(not self.latest.display))
            self.scroll_relative(y=-distance, animate=False)

    def finalized(self, block: MessageBlock) -> None:
        # A live block may have kept a distant page mounted. Finishing it
        # doesn't necessarily scroll, resize, or append another message.
        if block.parent is not self._pages.get(len(self._ends) - 1):
            self._request_window()

    def note_output(self) -> None:
        if self.latest.display and not self.latest.unread and not self.is_vertical_scroll_end:
            self.latest.sync(True, incoming=True)

    async def append_block(self, block: MessageBlock, *, incoming: bool = True) -> int:
        if incoming:
            self.note_output()
        index = len(self._ends) - 1
        if index < 0 or len(self._pages[index].children) >= PAGE_SIZE:
            index += 1
            slot = 0
            page = self._pages[index] = VerticalGroup(block)
            self._ends.append((self._ends[-1] if self._ends else 0) + 1)
            await self.mount(page)
        else:
            slot = len(self._pages[index].children)
            await self._pages[index].mount(block)
        self._request_window()
        return index * PAGE_SIZE + slot

    def reveal_message(self, ordinal: int) -> None:
        self._jump = divmod(ordinal, PAGE_SIZE)
        self._request_window()

    def cancel_jump(self) -> None:
        self._jump = None

    async def clear_blocks(self) -> None:
        self.cancel_jump()
        self._reading = None
        self.latest.sync(False)
        self.markdown.cache_clear()
        self._pages.clear()
        self._archived.clear()
        self._ends.clear()
        # Textual defers scroll_home/page requests until refresh. Restore
        # following after those old requests, before any new message jumps.
        self.call_after_refresh(self.anchor)
        await self.remove_children()
        # Empty containers may never be laid out again. Refresh Textual's lazy
        # child list now so the last displayed pages can be released on /clear.
        _ = self.displayed_children
        self.anchor()

    def reveal_block(self, block: MessageBlock) -> None:
        # scroll_to_widget would include the page's virtual spacer margin.
        if block.is_attached:
            self._reading = None
            if not self.max_scroll_y:
                return
            if self._row(block) >= self.max_scroll_y:
                if not self.is_vertical_scroll_end:
                    self.scroll_end(animate=False, immediate=True)
            else:
                self.scroll_to(y=self._row(block), animate=False, immediate=True)

    @staticmethod
    def _row(block: MessageBlock) -> int:
        return block.parent.virtual_region.y + block.virtual_region.y

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self._request_window()

    def on_resize(self, event: Resize) -> None:
        self._request_window()

    def _request_window(self) -> None:
        if self._ends and not self._window_pending:
            self._window_pending = True
            self.call_after_refresh(self._sync_window)

    def _sync_window(self) -> None:
        self._window_pending = False
        if not self._pages or not self.is_attached:
            return
        # Textual can update the offset before the new scroll range. Only
        # decide whether to show the return row once layout has settled.
        # While anchored, a growing page can change the scroll range one
        # layout pass before Textual moves the viewport to the new end.
        reading = self._anchor_released and self.max_scroll_y > 0 and not self.is_vertical_scroll_end
        self.latest.sync(reading)
        tail = len(self._ends) - 1
        top = self.scroll_offset.y
        for index in sorted(self._pages):
            height = self._pages[index].region.height
            previous = self._ends[index - 1] if index else 0
            delta = previous + height - self._ends[index]
            if height and delta:
                for downstream in range(index, len(self._ends)):
                    self._ends[downstream] += delta
        # Hold the same message at the top when a restored page reflows.
        if self._reading is not None and reading:
            block, old_top, offset = self._reading
            if old_top == top and block.is_attached:
                new_top = self._row(block) + min(offset, max(0, block.region.height - 1))
                if new_top != top:
                    self.scroll_to(y=new_top, animate=False, immediate=True)
                    top = self.scroll_offset.y
        self._reading = None
        anchor = self._pages.get(bisect_right(self._ends, top))
        if anchor and reading:
            for block in anchor.children:
                position = self._row(block)
                # The gap below a message belongs to the next visible block.
                # Preserve its negative offset instead of exposing a line of
                # the previous message when the viewport changes width.
                if top < position + block.virtual_region.height:
                    self._reading = (block, top, top - position)
                    break
        start = max(0, bisect_right(self._ends, top) - 1)
        stop = min(tail + 1, bisect_right(self._ends, top + self.size.height) + 2)
        wanted = set(range(start, stop)) | {tail}

        if self._jump is not None:
            index, slot = self._jump
            wanted.add(index)
            page = self._pages.get(index)
            if page is not None and page.region.height:
                self._jump = None
                self.reveal_block(page.children[slot])
                self._request_window()
                return
            self._request_window()

        removed = []
        for index in self._pages.keys() - wanted:
            page = self._pages[index]
            if not page.region.height:
                continue
            snapshots = []
            for block in page.children:
                restore = block.snapshot()
                if restore is None:  # An assistant reply or tool call is still live.
                    break
                snapshots.append(restore)
            else:
                self._archived[index] = snapshots
                removed.append(self._pages.pop(index))
        if removed:
            self.remove_children(removed)
        for index in sorted(wanted - self._pages.keys(), reverse=True):
            before = self._pages[min(key for key in self._pages if key > index)]
            page = self._pages[index] = VerticalGroup(*(restore() for restore in self._archived.pop(index)))
            self.mount(page, before=before)
            self._request_window()

        # Top margins stand in for any number of contiguous unmounted pages.
        previous_end = 0
        for index in sorted(self._pages):
            gap = (self._ends[index - 1] if index else 0) - previous_end
            page = self._pages[index]
            if page.styles.margin.top != gap:
                page.styles.margin = (gap, 0, 0, 0)
            previous_end = self._ends[index]
