"""Fold native text paste events without treating typed labels as placeholders."""

from __future__ import annotations

from dataclasses import dataclass

from textual.widgets import TextArea
from textual.widgets.text_area import Edit, EditResult


@dataclass(frozen=True)
class _Fold:
    start: int
    end: int
    raw: str


@dataclass
class _PasteEdit(Edit):
    """Keep ranges in the same undo/redo transaction as their visible labels."""

    before: tuple[_Fold, ...]
    start: int
    end: int
    raw: str

    def do(self, text_area: PasteTextArea, record_selection: bool = True) -> EditResult:
        result = super().do(text_area, record_selection)
        new_end = text_area.document.get_index_from_location(result.end_location)
        delta = new_end - self.end
        updated = [fold for fold in self.before if fold.end <= self.start]
        if self.raw:
            updated.append(_Fold(self.start, new_end, self.raw))
        updated.extend(
            _Fold(fold.start + delta, fold.end + delta, fold.raw)
            for fold in self.before if fold.start >= self.end
        )
        text_area._folds = tuple(updated)
        return result

    def undo(self, text_area: PasteTextArea) -> EditResult:
        result = super().undo(text_area)
        text_area._folds = self.before
        return result


class PasteTextArea(TextArea):
    _folds: tuple[_Fold, ...] = ()

    def load_text(self, text: str) -> None:
        self._folds = ()
        super().load_text(text)

    @property
    def expanded_text(self) -> str:
        return self._expand_range(0, len(self.text)) if self._folds else self.text

    def _expand_range(self, start: int, end: int) -> str:
        text = self.text
        parts = []
        for fold in self._folds:
            if fold.end <= start or fold.start >= end:
                continue
            parts.extend((text[start:fold.start], fold.raw))
            start = fold.end
        parts.append(text[start:end])
        return "".join(parts)

    def expanded_cursor(self) -> tuple[int, int]:
        if not self._folds:
            return self.cursor_location
        prefix = self._expand_range(0, self.document.get_index_from_location(self.cursor_location))
        prefix = prefix.replace("\r\n", "\n").replace("\r", "\n")
        return prefix.count("\n"), len(prefix.rsplit("\n", 1)[-1])

    def action_expand_pastes(self) -> None:
        if self._folds:
            cursor = self.expanded_cursor()
            self.load_text(self.expanded_text)
            self.move_cursor(cursor)

    def action_copy(self) -> None:
        if not self._folds or self.selection.is_empty:
            return super().action_copy()
        start, end = sorted(self.selection)
        index = self.document.get_index_from_location
        self.app.copy_to_clipboard(self._expand_range(index(start), index(end)))

    def fold_paste(self, raw: str) -> bool:
        if self.read_only or raw.lstrip().startswith("/") or self.text.lstrip().startswith("/"):
            return False
        lines = raw.count("\n") + raw.count("\r") - raw.count("\r\n") + 1
        if lines <= 10 and len(raw) <= 1000:
            return False
        size = f"{lines} 行" if lines > 1 else f"{len(raw)} 字符"
        self.history.checkpoint()
        self._edit_folds(Edit(f"[已粘贴 {size} · F2 展开]", *self.selection, False), raw)
        self.history.checkpoint()
        self.focus()
        return True

    def edit(self, edit: Edit) -> EditResult:
        if not self._folds:
            return super().edit(edit)
        return self._edit_folds(edit)

    def _edit_folds(self, edit: Edit, raw: str = "") -> EditResult:
        # Labels are atomic. A deletion touching a label removes it completely.
        # Typing inside one inserts after it, never overwriting hidden content.
        document = self.document
        start = document.get_index_from_location(edit.top)
        # Cutting the final line can use a synthetic end one row past the document.
        end = document.get_index_from_location(min(edit.bottom, document.end))
        for fold in self._folds:
            if fold.start < start < fold.end and start == end:
                start = end = fold.end
            elif fold.start < end and fold.end > start:
                start = min(start, fold.start)
                end = max(end, fold.end)
        replaced = self._expand_range(start, end) if end > start else ""
        result = super().edit(_PasteEdit(
            edit.text, document.get_location_from_index(start), document.get_location_from_index(end),
            edit.maintain_selection_offset, self._folds, start, end, raw,
        ))
        # The TextArea history keeps the label for undo, Ctrl+X needs the original.
        return EditResult(result.end_location, replaced)
