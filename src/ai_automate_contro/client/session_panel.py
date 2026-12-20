"""Browse local sessions without opening a model or switching the active thread."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual.widgets import Input

from ai_automate_contro.client.search_panel import SearchPanel

if TYPE_CHECKING:
    from ai_automate_contro.ai.session_store import AITerminalSessionSummary
    from ai_automate_contro.client.backend import AgentClientBackend


class SessionPanel(SearchPanel):
    def __init__(self, backend: AgentClientBackend, thread: str, attachments: int) -> None:
        super().__init__([])
        self.backend = backend
        self.thread = thread
        self.attachments = attachments
        self.sessions: dict[str, AITerminalSessionSummary] = {}
        self.empty_message = "正在读取会话…"

    def on_mount(self) -> None:
        self.query_one(Input).placeholder = "搜索会话 ID 或最近对话"
        self.run_worker(self._load(), name="list-sessions")

    async def _load(self) -> None:
        try:
            sessions = await self.backend.list_sessions()
        except Exception as error:
            self.empty_message = f"读取会话失败\n{error}"
        else:
            self.sessions = {session.thread_id: session for session in sessions}
            self.empty_message = "没有匹配项" if sessions else "还没有保存的会话"
        if self.is_current:
            self._filter(self.query_one(Input).value.strip().casefold())

    def _filter(self, query: str) -> None:
        rows = []
        self.matches = []
        for thread, session in self.sessions.items():
            user = session.latest_user_preview
            reply = session.latest_assistant_preview
            if query and query not in f"{thread} {user} {reply}".casefold():
                continue
            prefix = "当前 " if thread == self.thread else ""
            label = f"{prefix}{thread}  {user or reply}".replace("\n", " ")
            rows.append(Text(label, no_wrap=True, overflow="ellipsis"))
            self.matches.append(thread)
        self.options.clear_options().add_options(rows)
        self.options.highlighted = 0 if rows else None
        self._preview()

    def _preview(self) -> None:
        index = self.options.highlighted
        if index is None:
            self.usage.update(self.empty_message)
            return
        session = self.sessions[self.matches[index]]
        lines = []
        if self.attachments:
            lines.append(f"恢复将清除 {self.attachments} 张待发图片")
        date = session.last_timestamp[:16].replace("T", " ")
        lines.append(f"{date}  {session.message_count} 条消息")
        for label, text in (("提问", session.latest_user_preview), ("回答", session.latest_assistant_preview)):
            if text:
                lines.append(f"{label}  {text}")
        self.usage.update("\n".join(lines))
