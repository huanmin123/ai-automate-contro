"""Pinned context and read-only details for the current human decision."""

from __future__ import annotations

from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static


class ApprovalDetails(ModalScreen[None]):
    BINDINGS = [Binding("escape", "dismiss", "返回", priority=True)]
    DEFAULT_CSS = """
    ApprovalDetails {
        background: #101214;
        padding: 0 1;
    }
    ApprovalDetails .hint {
        color: #e8c77a;
        height: 1;
        text-wrap: nowrap;
    }
    ApprovalDetails VerticalScroll {
        height: 1fr;
    }
    """

    def __init__(self, prompt: str, *, waiting: bool = False) -> None:
        super().__init__()
        self.prompt = prompt
        self.waiting = waiting

    def compose(self) -> ComposeResult:
        yield Static("人工确认 · 只读" if self.waiting else "审批详情 · 只读", classes="hint")
        with VerticalScroll():
            yield Static(Text(self.prompt))
        yield Static("Esc 返回 · PgUp/PgDn 翻页", classes="hint")


class ApprovalNotice(Static):
    DEFAULT_CSS = """
    ApprovalNotice {
        height: 2;
        padding: 0 1;
        color: #e8c77a;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self.display = False
        self.prompt = ""
        self.wait_key: tuple[str, str] | None = None
        self._title = ""
        self._target = ""

    def set_request(self, prompt: str = "", data: dict[str, Any] | None = None) -> None:
        if isinstance(self.app.screen, ApprovalDetails):
            self.app.screen.dismiss()
        self.prompt = prompt
        self.display = bool(prompt)
        self.wait_key = None
        if data and data.get("approval_kind") == "active_wait":
            self.wait_key = (data.get("wait_type", ""), data.get("wait_prompt") or prompt)
        self.styles.height = self.rows
        if not prompt or data is None:
            self._title = self._target = ""
            self.update("")
            return
        if self.waiting:
            self._title = " ".join(str(data.get("wait_prompt") or prompt).split())
            self._target = ""
            self._render_request()
            return
        count = data.get("approval_count")
        tool = " ".join(str(data.get("first_tool") or "").split())
        if isinstance(count, int) and count > 1:
            self._title = f"共{count}项 · 首项 {tool}"
        elif count == 1:
            self._title = f"待批 1 项 · {tool}"
        else:
            self._title = "待审批"
        target = str(data.get("first_target") or "")
        self._target = target.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
        self._render_request()

    @property
    def waiting(self) -> bool:
        return self.wait_key is not None

    @property
    def rows(self) -> int:
        return 1 if self.waiting else 2

    def on_resize(self) -> None:
        if self.display:
            self._render_request()

    def _render_request(self) -> None:
        hint = "Ctrl+G 详情"
        if self.waiting:
            self.update(Text(f"{hint} · {self._title}"))
            return
        target = self._target
        if target:
            # Prefer the identifying end of long workspace paths.
            space = max(1, self.size.width - cell_len(hint + " · "))
            if cell_len(target) > space:
                target = "…" + target[-space:]
                while cell_len(target) > space:
                    target = "…" + target[2:]
            hint += " · " + target
        self.update(Text(self._title + "\n" + hint))
