"""Drive the live queue while the first turn owns the backend."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from ai_automate_contro.client.backend import CONFIRM_CURRENT_WAIT, FEEDBACK_OR_CORRECTION
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.queue_panel import QueuePanel
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_queue() -> dict[str, Any]:
    from ai_automate_contro.client.self_check import InterruptibleBackend, QueueBatchBackend, _wait_until_idle

    checks = {}
    backend = QueueBatchBackend()
    app = AICTextualApp(backend)
    async with app.run_test(size=(40, 16)) as pilot:
        composer = app.query_one(Composer)
        for message in ("第一轮", "重复", "重复", "末条"):
            composer.text = message
            await pilot.press("enter")
        composer.text = "保留草稿"
        composer.move_cursor((0, 2))
        await pilot.press("f4", "down", "enter")
        panel = app.screen
        checks["edit"] = isinstance(panel, QueuePanel) and panel.editor.text == "重复"
        for invalid in ("  ", " /approve", "[图片 #1]"):
            panel.editor.load_text(invalid)
            await pilot.press("ctrl+s")
            checks[f"reject_{invalid}"] = app.screen is panel and list(app._queue) == ["重复", "重复", "末条"]
        panel.editor.load_text("新内容\n第二行")
        await pilot.press("ctrl+s")
        checks["duplicate"] = list(app._queue) == ["重复", "新内容\n第二行", "末条"]
        await pilot.click("#pending_queue_panel")
        await pilot.press("delete")
        checks["withdraw"] = list(app._queue) == ["新内容\n第二行", "末条"]
        checks["draft"] = composer.has_focus and composer.text == "保留草稿" and composer.cursor_location == (0, 2)
        await pilot.press("f4", "enter", "x", "escape")
        checks["cancel"] = backend.messages == ["第一轮"] and app._queue[0] == "新内容\n第二行"
        await pilot.press("f4", "enter")
        panel = app.screen
        panel.editor.load_text("迟到修改")
        backend.release.set()
        await pilot.pause()
        checks["paused"] = not app._busy and backend.messages == ["第一轮"] and len(app._queue) == 2
        await pilot.press("ctrl+s")
        await _wait_until_idle(app, pilot, attempts=20)
        checks["save_after_turn"] = backend.messages == ["第一轮", "迟到修改\n\n末条"]

    for editing in (False, True):
        backend = QueueBatchBackend()
        app = AICTextualApp(backend)
        async with app.run_test(size=(60, 18)) as pilot:
            composer = app.query_one(Composer)
            for message in ("第一轮", "原文"):
                composer.text = message
                await pilot.press("enter")
            await pilot.press("f4")
            panel = app.screen
            if editing:
                await pilot.press("enter")
                panel.editor.load_text("放弃修改")
            backend.release.set()
            if editing:
                await pilot.pause()
                checks["cancel_paused"] = not app._busy and list(app._queue) == ["原文"]
            else:
                await _wait_until_idle(app, pilot, attempts=20)
                await pilot.press("enter", "delete")
                checks["departed"] = (
                    app.screen is panel and panel.editing is None and "已出队" in str(panel.hint.content)
                    and backend.messages == ["第一轮", "原文"]
                )
            await pilot.press("escape")
            await _wait_until_idle(app, pilot, attempts=20)
            checks["cancel_after_turn" if editing else "browse"] = backend.messages == ["第一轮", "原文"]

    backend = QueueBatchBackend()
    app = AICTextualApp(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        composer = app.query_one(Composer)

        async def submit(text: str) -> None:
            composer.text = text
            await pilot.press("enter")

        await submit("第一轮")
        await submit("待处理")
        await pilot.press("f4", "enter")
        earlier = app._queue[0]
        await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "new-thread"}))
        await pilot.pause()
        checks["switch"] = app.screen is app.default_screen and not app.change_queued(earlier, None)
        await submit("/image 文件.png")
        await submit("附图")
        await submit("/approve")
        checks["commands"] = not any(app.can_edit_queued(item) for item in app._queue)
        before = list(app._queue)
        await pilot.press("f4", "down", "delete", "down", "enter", "escape")
        checks["readonly"] = list(app._queue) == before and composer.has_focus
        app._promote_queue_for_intervention()
        checks["intervention"] = len(app._queue) == 1 and not app.can_edit_queued(app._queue[0])
        app._backend_status["pending_approval"] = True
        app._backend_status["pending_approval_kind"] = "tool_approval"
        await submit("审批期间")
        app._backend_status.clear()
        app._backend_status["pending_attachments"] = 1
        await submit("附件期间")
        app._backend_status.clear()
        checks["protected"] = not any(app.can_edit_queued(item) for item in app._queue)
        backend.release.set()
        await _wait_until_idle(app, pilot)

    class DelayedInterrupt(QueueBatchBackend):
        def __init__(self, scenario: str) -> None:
            super().__init__()
            self.scenario = scenario
            self.decision = asyncio.Event()
            self.in_flight = asyncio.Event()
            self.calls = 0

        async def stream(self, message: str) -> AsyncIterator[ClientEvent]:
            self.messages.append(message)
            if len(self.messages) == 1:
                yield ClientEvent("assistant_delta", text="开头")
                if self.scenario != "stream_error":
                    yield ClientEvent("tool_started", title="read_file")
                await self.release.wait()
                self.in_flight.set()
                if self.scenario == "stream_error":
                    raise RuntimeError("原流异常")
                if self.scenario == "success":
                    return  # Stream closes before interrupt() acknowledges.
                yield ClientEvent("assistant_delta", text="结尾")
                yield ClientEvent("tool_finished", title="read_file", text="读取完成", data={"ok": True})
            yield ClientEvent("assistant_done")

        async def interrupt(self) -> ClientEvent:
            self.calls += 1
            self.release.set()
            await self.decision.wait()
            if self.scenario == "success":
                return ClientEvent("interrupted", text="已中断")
            return ClientEvent("error", text="未能停止")

    for scenario in ("failed", "success", "stream_error"):
        backend = DelayedInterrupt(scenario)
        app = AICTextualApp(backend)
        async with app.run_test(size=(60, 18)) as pilot:
            composer = app.query_one(Composer)
            for message in ("运行中", "甲", "乙"):
                composer.text = message
                await pilot.press("enter")
            app._handle_escape_key()
            app._handle_escape_key()
            await asyncio.wait_for(backend.in_flight.wait(), timeout=1)
            composer.text = "后来"
            await pilot.press("enter")
            checks[f"pending_{scenario}"] = (
                backend.calls == 1 and backend.messages == ["运行中"] and list(app._queue) == ["甲", "乙", "后来"]
                and app._current_assistant is not None and app._current_assistant.streaming
                and (scenario == "stream_error" or bool(app._active_tools))
                and not any(role == "error" for role, _ in app._transcript_records)
            )
            backend.decision.set()
            await _wait_until_idle(app, pilot, attempts=20)
            records = app._transcript_records
            tools = [text for role, text in records if role == "tool"]
            checks[f"settled_{scenario}"] = (
                not app._active_tools and not app._suppressed_turn_ids and not app._interrupting
            )
            if scenario == "stream_error":
                checks["resume_error"] = (
                    any(role == "error" and "原流异常" in text for role, text in records)
                    and backend.messages == ["运行中", "甲\n\n乙\n\n后来"]
                )
            elif scenario == "success":
                checks["interrupted_tool"] = len(tools) == 1 and "已中断" in tools[0]
                checks["separate"] = backend.messages == ["运行中", "甲\n\n乙", "后来"]
            else:
                checks["completed_tool"] = len(tools) == 1 and "已中断" not in tools[0]
                checks["resume"] = (
                    backend.messages == ["运行中", "甲\n\n乙\n\n后来"]
                    and ("assistant", "开头结尾") in records and ("error", "未能停止") in records
                )

    # A restored manual wait can exist without a live UI turn. Two feedback
    # classifications may complete while the same interrupt is being decided.
    class IdleInterrupt(DelayedInterrupt):
        async def stream(self, message: str) -> AsyncIterator[ClientEvent]:
            self.messages.append(message)
            yield ClientEvent("assistant_done")

    for success in (False, True):
        backend = IdleInterrupt("success" if success else "failed")
        app = AICTextualApp(backend)
        async with app.run_test(size=(52, 16)) as pilot:
            pending = asyncio.create_task(app._intervene_with_pre_echoed_input("第一条反馈"))
            await asyncio.wait_for(backend.release.wait(), timeout=1)
            await app._intervene_with_pre_echoed_input("后来反馈")
            app._handle_escape_key()
            backend.decision.set()
            await pending
            if success:
                await _wait_until_idle(app, pilot, attempts=20)
            else:
                await pilot.pause()
            expected = ["第一条反馈", "后来反馈"]
            checks[f"idle_feedback_{success}"] = (
                backend.calls == 1 and not app._interrupting
                and backend.messages == (expected if success else [])
                and list(app._queue) == ([] if success else expected)
            )

    backend = IdleInterrupt("success")
    app = AICTextualApp(backend)
    async with app.run_test(size=(52, 16)) as pilot:
        pending = asyncio.create_task(app._intervene_with_pre_echoed_input("关闭时不发送"))
        await asyncio.wait_for(backend.release.wait(), timeout=1)
        await app._close_client()
        backend.decision.set()
        await pending
        await pilot.pause()
        checks["closed"] = not app._interrupting and not app._queue and not backend.messages

    class PausedEcho(AICTextualApp):
        async def _add_message(self, text, *, role, **kwargs):
            if role == "user":
                echo_started.set()
                await echo_release.wait()
            return await super()._add_message(text, role=role, **kwargs)

    echo_started, echo_release = asyncio.Event(), asyncio.Event()
    backend = InterruptibleBackend()
    app = PausedEcho(backend)
    async with app.run_test(size=(60, 18)) as pilot:
        app.query_one(Composer).text = "尚未发出"
        await pilot.press("enter")
        await asyncio.wait_for(echo_started.wait(), timeout=1)
        app._handle_escape_key()
        await pilot.pause()
        echo_release.set()
        await pilot.pause(0.1)
        checks["interrupt_echo"] = not backend.messages and not app._busy
        if backend.messages:
            await backend.interrupt()

    class LateFeedback(IdleInterrupt):
        async def status_snapshot(self):
            return {"thread_id": "wait", "pending_approval": not self.calls,
                    "pending_approval_kind": "active_wait", "active_wait": {"prompt": "等待确认"}}

        async def classify_active_turn_input(self, message, *, context=None):
            if message == "乙反馈":
                await classification.wait()
            return FEEDBACK_OR_CORRECTION

        async def stream(self, message):
            self.messages.append(message)
            if message in ("运行", "甲反馈"):
                await finish.wait()
            yield ClientEvent("assistant_done")

    for busy, early in ((False, False), (True, False), (False, True), (True, True)):
        classification, finish = asyncio.Event(), asyncio.Event()
        backend = LateFeedback("success")
        app = AICTextualApp(backend)
        async with app.run_test(size=(60, 18)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            if busy:
                app._backend_status.clear()
                composer.text = "运行"
                await pilot.press("enter")
                app._backend_status = await backend.status_snapshot()
            if early:
                composer.text = "乙反馈"
                await pilot.press("enter")
            composer.text = "甲反馈"
            await pilot.press("enter")
            await asyncio.wait_for(backend.release.wait(), timeout=1)
            if not early:
                composer.text = "乙反馈"
                await pilot.press("enter")
            backend.decision.set()
            await pilot.pause(0.1)
            classification.set()
            await pilot.pause(0.1)
            checks[f"late_preserves_turn_{busy}_{early}"] = backend.calls == 1 and backend.messages[-1:] == ["甲反馈"]
            finish.set()
            await _wait_until_idle(app, pilot, attempts=20)
            checks[f"late_delivered_{busy}_{early}"] = backend.messages[-2:] == ["甲反馈", "乙反馈"]

    class RepeatedWait(IdleInterrupt):
        async def stream(self, message):
            self.messages.append(message)
            if message == "两次确认":
                for proceed in advances:
                    yield ClientEvent("approval_requested", text="继续吗", data={
                        "approval_kind": "active_wait", "wait_prompt": "继续吗", "wait_type": "manual_confirm",
                    })
                    await proceed.wait()
            yield ClientEvent("assistant_done")

        async def classify_active_turn_input(self, message, *, context=None):
            if message != "快速确认":
                await classification.wait()
            return FEEDBACK_OR_CORRECTION if message == "旧反馈" else CONFIRM_CURRENT_WAIT

        async def confirm_active_wait(self, message):
            confirmations.append(message)
            advances[len(confirmations) - 1].set()
            yield ClientEvent("status", text="已确认")

        async def status_snapshot(self):
            return {"thread_id": "same", "pending_approval": len(confirmations) == 1,
                    "pending_approval_kind": "active_wait", "active_wait": {
                        "prompt": "继续吗", "wait_type": "manual_confirm",
                    }}

    for late in ("慢确认", "旧反馈"):
        backend = RepeatedWait("success")
        advances = [asyncio.Event(), asyncio.Event()]
        confirmations = []
        classification = asyncio.Event()
        app = AICTextualApp(backend)
        async with app.run_test(size=(60, 18)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            for message in ("两次确认", late, "快速确认"):
                composer.text = message
                await pilot.press("enter")
            await pilot.pause()
            classification.set()
            await pilot.pause(0.1)
            checks[f"same_prompt_{late}"] = (
                confirmations == ["快速确认"] and not backend.calls and app._busy
                and len([r for r in app._transcript_records if r[0] == "approval"]) == 2
                and list(app._queue) == (["旧反馈"] if late == "旧反馈" else [])
            )
            backend.decision.set()
            advances[1].set()
            await _wait_until_idle(app, pilot, attempts=20)

    class PendingReply(RepeatedWait):
        async def confirm_active_wait(self, message):
            confirmations.append(message)
            await notification.wait()
            yield ClientEvent("status", text="已确认")

    backend = PendingReply("success")
    confirmations = []
    advances = [asyncio.Event(), asyncio.Event()]
    notification = asyncio.Event()
    classification = asyncio.Event()
    classification.set()
    app = AICTextualApp(backend)
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        for message in ("两次确认", "首次答复", "重复答复"):
            composer.text = message
            await pilot.press("enter")
        await pilot.press("escape")
        checks["inflight_wait"] = confirmations == ["首次答复"] and composer.text == "重复答复"
        notification.set()
        await pilot.pause()
        advances[0].set()
        await pilot.pause()
        composer.text = "第二次答复"
        await pilot.press("enter")
        checks["fresh_wait"] = confirmations == ["首次答复", "第二次答复"]
        advances[1].set()
        await _wait_until_idle(app, pilot, attempts=20)

    class RetryInterrupt(InterruptibleBackend):
        async def interrupt(self) -> ClientEvent:
            if not self.interrupt_calls:
                self.interrupt_calls += 1
                raise RuntimeError("测试中断失败")
            return await super().interrupt()

    backend = RetryInterrupt()
    app = AICTextualApp(backend)
    async with app.run_test(size=(60, 18)) as pilot:
        composer = app.query_one(Composer)
        composer.text = "运行中"
        await pilot.press("enter")
        app._handle_escape_key()
        app._handle_escape_key()
        await pilot.pause()
        checks["interrupt_once"] = (
            backend.interrupt_calls == 1 and app._busy and not app._interrupting
            and not app._suppressed_turn_ids and "中断失败" in app._format_status_line()
        )
        composer.text = "继续"
        await pilot.press("enter")
        app._handle_escape_key()
        app._handle_escape_key()
        await _wait_until_idle(app, pilot)
        checks["interrupt_retry"] = (
            backend.interrupt_calls == 2 and backend.messages == ["运行中", "继续"] and not app._busy
        )
    return {"name": "textual_client_queue_edits", "passed": all(checks.values()), "detail": checks}
