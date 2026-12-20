"""Offline checks for structured approval prompts and keyboard choices."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from textual.containers import VerticalScroll

from ai_automate_contro.client.approval_view import ApprovalDetails, ApprovalNotice
from ai_automate_contro.client.backend import FakeAgentBackend, _client_event_from_terminal_event
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import (
    AICTextualApp, ApprovalBlock, CommandPalette, Composer, _format_approval_text,
)


class _ApprovalBackend(FakeAgentBackend):
    def __init__(self) -> None:
        super().__init__()
        self.submitted: list[str] = []

    async def status_snapshot(self) -> dict[str, Any]:
        return {"thread_id": "A", "pending_approval": True, "pending_approval_kind": "tool_approval"}

    async def stream(self, message: str) -> AsyncIterator[ClientEvent]:
        self.submitted.append(message.rstrip())
        yield ClientEvent("assistant_done")


def _long_approval_event() -> ClientEvent:
    from langgraph.types import Interrupt

    from ai_automate_contro.ai.terminal_state import AITerminalStateMixin

    class Capture(AITerminalStateMixin):
        def _emit_event(self, event):
            self.event = event

    terminal = Capture()
    terminal._print_interrupts([Interrupt(value={"action_requests": [
        {
            "name": "apply_debug_patch_after_approval",
            "args": {"workspace": "调试/[bold]/任务A", "files": [f"plan{i}.json" for i in range(30)]},
        },
        {"name": "run_plan", "args": {"plan_path": "第二个操作"}},
    ]})])
    return _client_event_from_terminal_event(terminal.event)


async def check_approval_choices() -> dict[str, Any]:
    backend = _ApprovalBackend()
    app = AICTextualApp(backend)
    checks: dict[str, bool] = {}
    prompt = (
        'AI 请求执行受保护工具。\n1. 工具：run_plan\n{"path":"登录验证/[bold]/plan.json"}\n'
        "输入 /approve 批准执行，或输入 /reject <原因> 拒绝并继续会话。"
    )
    request = ClientEvent("approval_requested", text=prompt, data={"approval_kind": "tool_approval"})
    async with app.run_test(size=(62, 18)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        palette = app.query_one(CommandPalette)
        notice = app.query_one(ApprovalNotice)
        await pilot.resize_terminal(48, 16)
        long_request = _long_approval_event()
        await app._handle_client_event(long_request)
        await pilot.press("tab")
        await pilot.pause()
        visible = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
        checks["pinned_batch"] = (
            "共2项" in visible and "apply_debug_patch_after_approval" in visible and "任务A" in visible
            and "Ctrl+G" in visible and "/reject" in visible and "/approve" in visible
            and not app._transcript.latest.display and not app._welcome.display
            and ("approval", notice.prompt) in app._transcript_records
        )
        await pilot.press("ctrl+g", "pagedown")
        await pilot.pause(0.25)
        details = app.screen
        checks["full_details"] = (
            isinstance(details, ApprovalDetails) and long_request.text in details.prompt
            and details.query_one(VerticalScroll).scroll_y > 0
        )
        await pilot.press("escape")
        checks["details_escape"] = app.screen is app.default_screen and palette.display and not backend.submitted
        await pilot.press("escape")
        composer.text = "长请求草稿"
        composer.move_cursor((0, 2))
        await app._clear_transcript()
        await pilot.press("ctrl+g")
        checks["clear_keeps_details"] = isinstance(app.screen, ApprovalDetails) and long_request.text in app.screen.prompt
        await pilot.press("escape")
        checks["details_draft"] = composer.has_focus and composer.text == "长请求草稿" and composer.cursor_location == (0, 2)
        await pilot.press("ctrl+g")
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "A", "pending_approval": False}))
        await pilot.pause()
        checks["details_expired"] = app.screen is app.default_screen and not notice.display and not notice.prompt
        composer.clear()
        await pilot.resize_terminal(62, 18)
        await app._handle_client_event(request)
        body = app.query_one(ApprovalBlock).text
        checks["typed_prompt"] = (
            prompt in body and "Playwright" not in body and body.count("/approve") == 1
            and "[bold]" in str(app.query_one(ApprovalBlock).content)
        )
        await pilot.press("enter", "tab")
        checks["menu"] = [item.name for item in palette.commands] == ["reject", "approve"] and "整批" in str(palette.content)
        checks["menu_hint"] = "Enter 填入" in app._format_status_line() and "Enter 填入" in str(composer.placeholder)
        await pilot.press("escape")
        checks["escape"] = not palette.display and not backend.submitted and not composer.text
        composer.text = "保留草稿"
        await pilot.press("tab")
        checks["draft"] = composer.text == "保留草稿" and not palette.display and "Tab 选择" not in app._format_status_line()
        composer.clear()
        await pilot.pause()
        app._queue.append("在队列中")
        await pilot.press("tab")
        checks["queued"] = not palette.display
        app._queue.clear()
        await pilot.press("tab", "down", "enter")
        checks["preview"] = composer.text == "/approve " and not palette.display and not backend.submitted
        checks["preview_hint"] = "Enter 提交" in app._format_status_line()
        await app._handle_client_event(request)
        await pilot.press("enter")
        checks["new_request"] = not backend.submitted and not composer.text
        await pilot.press("ctrl+z", "enter")
        checks["expired_undo"] = not backend.submitted and not composer.text
        for source in ("slash", "help"):
            if source == "slash":
                await pilot.press("slash", "a", "tab")
            else:
                await app._handle_local_command("/help")
                await pilot.press("a", "p", "p", "enter")
            filled = composer.text == "/approve "
            await app._handle_client_event(request)
            await pilot.press("enter")
            checks[f"{source}_expired"] = filled and not backend.submitted and not composer.text
        await pilot.press("tab", "down", "enter")
        state = await backend.status_snapshot()
        await app._handle_client_event(ClientEvent("context_updated", data={**state, "thread_id": "B"}))
        await pilot.press("ctrl+z", "enter")
        checks["thread_change"] = not backend.submitted and not composer.text and not notice.display
        await pilot.press("tab")
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "B", "pending_approval": False}))
        await pilot.press("enter")
        checks["expired"] = not palette.display and not backend.submitted
        await app._handle_client_event(ClientEvent("context_updated", data=state))
        await pilot.press("tab", "enter", "n", "o")
        await app._handle_client_event(request)
        await pilot.press("enter")
        checks["expired_edit"] = (
            not backend.submitted and composer.text == "/reject no" and "审批已变化" in app._format_status_line()
        )
        composer.clear()
        await pilot.pause()
        await pilot.press("tab", "down", "enter", "enter", "enter")
        checks["approve_once"] = backend.submitted == ["/approve"]
        await app._handle_client_event(request)
        await pilot.press("ctrl+z", "enter")
        checks["submitted_undo"] = backend.submitted == ["/approve"] and not composer.text
        await pilot.press("tab", "enter")
        checks["reject_preview"] = composer.text == "/reject " and backend.submitted == ["/approve"]
        await pilot.press("n", "o", "enter")
        checks["reject_reason"] = backend.submitted == ["/approve", "/reject no"]
        composer.text = "/approve"
        await pilot.press("enter")
        checks["manual"] = backend.submitted == ["/approve", "/reject no", "/approve"]
        await app._handle_client_event(ClientEvent(
            "approval_requested", text="请完成登录", data={
                "approval_kind": "active_wait", "wait_type": "manual_confirm", "wait_prompt": "请完成登录",
            },
        ))
        await pilot.press("tab")
        handoff = list(app.query(ApprovalBlock))[-1].text
        checks["handoff"] = (
            notice.display and notice.waiting and not palette.display and "Playwright" in handoff
            and "/approve" not in handoff and "Esc 取消等待" in app._format_status_line()
        )
        await pilot.press("ctrl+g")
        details = app.screen
        await app._handle_client_event(ClientEvent("context_updated", data=dict(app._backend_status)))
        await pilot.pause()
        checks["wait_details"] = (
            isinstance(details, ApprovalDetails) and app.screen is details and details.prompt == handoff
        )
        await pilot.press("escape")
        checks["wait_return"] = composer.has_focus and len(backend.submitted) == 3 and notice.display
        await pilot.press("ctrl+g")
        await app._handle_client_event(ClientEvent("context_updated", data={"pending_approval": False}))
        await pilot.pause()
        checks["wait_expired"] = (
            not notice.display and app.screen is app.default_screen and "等待人工确认" not in app._format_status_line()
        )
    guidance = '请检查当前 Playwright 浏览器窗口和运行产物；确认通过后输入“继续”，要停止输入“停止”。'
    prompt = _format_approval_text(guidance, approval_kind="active_wait", wait_type="post_run_inspection")
    checks["single_hint"] = prompt.count("Playwright") == 1 and prompt.count("继续") == 1
    return {"name": "textual_client_approval_choices", "passed": all(checks.values()), "detail": checks}
