from __future__ import annotations

from typing import Any
from uuid import uuid4

from langgraph.types import Command

from ai_automate_contro.ai.run_turn import current_turn, protected_turn

from ai_automate_contro.ai.terminal_message_utils import (
    approval_decision_for_request,
    interrupt_action_requests,
)


class AITerminalApprovalMixin:
    def do_pending(self, _: str) -> None:
        """查看等待人工审批的请求。"""
        interrupts = self._current_interrupts()
        if not interrupts:
            self._emit_system_output("approval queue empty")
            return
        self._print_interrupts(interrupts)

    def do_approve(self, _: str) -> None:
        """批准等待中的补丁应用请求，并恢复 AI 图执行。"""
        interrupts = self._current_interrupts()
        if not interrupts:
            self._emit_error("当前没有等待审批的操作。")
            return
        decisions = [approval_decision_for_request(request) for request in interrupt_action_requests(interrupts)]
        self._approval_resume_active = True
        try:
            self._resume_agent({"decisions": decisions})
        finally:
            self._approval_resume_active = False

    def do_reject(self, arg: str) -> None:
        """拒绝等待中的补丁应用请求，并恢复 AI 图执行：reject [reason]"""
        interrupts = self._current_interrupts()
        if not interrupts:
            self._emit_error("当前没有等待审批的操作。")
            return
        message = arg.strip() or "用户拒绝应用补丁。"
        decisions = [{"type": "reject", "message": message} for _ in interrupt_action_requests(interrupts)]
        self._resume_agent({"decisions": decisions})

    @protected_turn
    def _resume_agent(self, resume_payload: dict[str, Any]) -> None:
        self._resume_turn_id = uuid4().hex
        try:
            final_state, streamed = self._invoke_graph_streaming(Command(resume=resume_payload))
        except Exception as error:
            self._emit_error(error)
            return
        finally:
            self._resume_turn_id = None
        if self._print_pending_interrupt(final_state):
            return
        current_turn.get().finished = True
        if streamed:
            return
        messages = list(final_state["messages"])
        last_message = self._last_assistant_message(messages)
        if last_message:
            self._emit_assistant_message(last_message)
