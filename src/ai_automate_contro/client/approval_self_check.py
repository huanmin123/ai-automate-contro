"""Offline checks for structured approval prompts and keyboard choices."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from textual.containers import VerticalScroll

from ai_automate_contro.client.approval_view import ApprovalDetails, ApprovalNotice
from ai_automate_contro.client.backend import FakeAgentBackend, _client_event_from_terminal_event
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import (
    AICTextualApp, ApprovalBlock, CommandPalette, Composer, TurnSummary, TurnSummaryBlock,
    _format_approval_text, _format_transcript_markdown,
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
        app._active_summary = TurnSummary("等待审批")
        await app._handle_client_event(long_request)
        await app._emit_turn_summary(app._active_summary)
        app._active_summary = None
        exported = _format_transcript_markdown(app._transcript_records)
        checks["pending_summary"] = (
            not app.query(TurnSummaryBlock) and len(app.query(ApprovalBlock)) == 1
            and long_request.text in exported and exported.count("本轮结果") == 1
        )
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
        resumed = TurnSummary("继续执行")
        resumed.approvals.append(prompt)
        resumed.tools_done.append("run_plan")
        await app._emit_turn_summary(resumed)
        checks["resumed_summary"] = "完成 run_plan" in app.query_one(TurnSummaryBlock).text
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
        await pilot.press(*"/approve")
        await app._handle_client_event(request)
        await pilot.press("ctrl+z", "enter")
        checks["manual_expired"] = not composer.text and not backend.submitted
        await pilot.press(*"/approve", "backspace")
        await app._handle_client_event(request)
        await pilot.press("ctrl+z")
        checks["manual_undo"] = composer.text != "/approve" and not backend.submitted
        composer.clear()
        await pilot.pause()
        await pilot.press(*"/reject no")
        await app._handle_client_event(ClientEvent("context_updated", data={**state, "thread_id": "C"}))
        await pilot.press("enter")
        checks["manual_switched"] = (
            composer.text == "/reject no" and not backend.submitted and "审批已变化" in app._format_status_line()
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
    checks.update(await _check_delayed_status())
    checks.update(await _check_escape_dispatch())
    checks["single_hint"] = prompt.count("Playwright") == 1 and prompt.count("继续") == 1
    return {"name": "textual_client_approval_choices", "passed": all(checks.values()), "detail": checks}


async def _check_delayed_status() -> dict[str, bool]:
    """A slow initial /status must not restore old prompts over later context."""
    class DelayedStatus(FakeAgentBackend):
        async def status_snapshot(self) -> dict[str, Any]:
            if started.is_set():
                return {"thread_id": "B", "pending_approval": False}
            started.set()
            await release.wait()
            return {
                "thread_id": "A", "pending_approval": source != "approval",
                "pending_approval_kind": "tool_approval" if source != "approval" else "",
            }

    checks = {}
    for source in ("event", "refresh", "approval"):
        started, release = asyncio.Event(), asyncio.Event()
        app = AICTextualApp(DelayedStatus())
        async with app.run_test(size=(60, 18)):
            try:
                await asyncio.wait_for(started.wait(), 2)
                if source == "refresh":
                    await app._refresh_backend_status()
                elif source == "event":
                    await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "B"}))
                else:
                    await app._handle_client_event(ClientEvent(
                        "approval_requested", text="新请求", data={"approval_kind": "tool_approval"},
                    ))
            finally:
                release.set()
            await app.workers.wait_for_complete()
            if source == "approval":
                checks["late_approval"] = app._is_tool_approval_pending() and app._approval_notice.display
            else:
                checks["late_" + source] = app._work_plan_thread_id == "B" and not app._is_tool_approval_pending()
    return checks


async def _check_escape_dispatch() -> dict[str, bool]:
    class BlockingDecision(_ApprovalBackend):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()
            self.resume = asyncio.Event()
            self.stops: list[str] = []
            self.interrupts = 0

        async def confirm_active_wait(self, message: str) -> AsyncIterator[ClientEvent]:
            self.stops.append(message)
            await self.release.wait()
            yield ClientEvent("error", text="测试等待失败")

        async def stream(self, message: str) -> AsyncIterator[ClientEvent]:
            self.submitted.append(message)
            yield ClientEvent("status", text="正在处理")
            yield ClientEvent("context_updated", data=await self.status_snapshot())
            yield ClientEvent("activity", data={"source_kind": "turn", "phase": "start"})
            await self.release.wait()
            if len(self.submitted) == 1:
                raise RuntimeError("测试拒绝失败")
            yield ClientEvent("assistant_delta", text="已继续")
            await self.resume.wait()

        async def interrupt(self) -> ClientEvent:
            self.interrupts += 1
            self.resume.set()
            return ClientEvent("interrupted", text="已中断")

    backend = BlockingDecision()
    app = AICTextualApp(backend)
    checks = {}
    async with app.run_test() as pilot:
        await pilot.pause()
        app._handle_escape_key()
        app._handle_escape_key()
        await pilot.press("escape")
        await pilot.pause()
        checks["reject_once"] = len(backend.submitted) == 1 and not app._queue and not backend.interrupts
        backend.release.set()
        await app.workers.wait_for_complete()
        await pilot.press("escape")
        await pilot.pause()
        checks["reject_retry"] = len(backend.submitted) == 2
        await pilot.press("escape")
        await pilot.pause()
        backend.resume.set()
        await app.workers.wait_for_complete()
        checks["interrupt_after_reject"] = backend.interrupts == 1

        backend.release.clear()
        await app._handle_client_event(ClientEvent(
            "approval_requested", text="等待操作", data={"approval_kind": "active_wait"},
        ))
        app._handle_escape_key()
        app._handle_escape_key()
        await pilot.press("escape")
        await pilot.pause()
        checks["stop_once"] = backend.stops == ["停止"] and backend.interrupts == 1
        backend.release.set()
        await app.workers.wait_for_complete()
    return checks
