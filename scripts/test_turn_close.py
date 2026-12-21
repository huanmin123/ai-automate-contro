"""Offline tests for ordinary and resumed turns in the real client backend."""
import asyncio
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_automate_contro.ai import terminal
from ai_automate_contro.ai.terminal_events import AITerminalEvent
from ai_automate_contro.client.backend import AITerminalBackend
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


class WaitingTerminal:
    def __init__(self):
        self.woken = Event()
        self.release = Event()
        self.trace = []
        self.stops = []
        self.graph = Mock()

    def _graph_config(self):
        return {}

    def client_status_snapshot(self):
        return {}

    def run_event_turn(self, message, sink, *, turn_stop=None):
        self.stops.append(turn_stop)
        self.trace.append(message)
        sink(AITerminalEvent("approval_requested"))
        if not self.release.wait(5):
            self.trace.append("timeout")
        self.trace.append("finished")

    def _cancel_agent_turn(self):
        self.trace.append("cancel")
        self.woken.set()
        return True

    def close(self):
        self.trace.append("closed")


class TurnClose(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.backend = AITerminalBackend(Path.cwd())
        self.terminal = self.backend._terminal = WaitingTerminal()
        self.addCleanup(self.terminal.release.set)

    async def start(self, message):
        stream = self.backend.stream(message)
        self.assertEqual((await anext(stream)).kind, "status")
        self.assertEqual((await asyncio.wait_for(anext(stream), 3)).kind, "approval_requested")
        return stream

    async def check_wait(self, task, message):
        terminal = self.terminal
        try:
            self.assertTrue(await asyncio.to_thread(terminal.woken.wait, 2))
            self.assertTrue(terminal.stops[0].is_set())
            self.assertEqual(terminal.trace, [message, "cancel"])
            self.assertFalse(task.done())
        finally:
            terminal.release.set()

    async def test_close_before_worker_runs(self):
        stream = self.backend.stream("never")
        await anext(stream)
        await stream.aclose()
        self.assertNotIn("never", self.terminal.trace)
        self.assertEqual(self.terminal.trace[-1], "closed")

    async def test_esc_before_dispatch(self):
        preparing = asyncio.Event()
        resume = asyncio.Event()

        async def prepare():
            preparing.set()
            await resume.wait()

        async def consume():
            return [event.kind async for event in self.backend.stream("never")]

        with patch.object(self.backend, "_prepare_interrupted_terminal_for_next_turn", prepare):
            consumer = asyncio.create_task(consume())
            await asyncio.wait_for(preparing.wait(), 2)
            interrupt = asyncio.create_task(self.backend.interrupt())
            await asyncio.sleep(0)
            resume.set()
            self.terminal.release.set()
            await interrupt
            await consumer
        self.assertNotIn("never", self.terminal.trace)
        self.assertIsNone(self.backend._active_worker)
        await self.backend.close()

    async def test_normal_turns_do_not_share_stop_signal(self):
        self.terminal.release.set()
        for message in ("ordinary", "/approve"):
            self.assertEqual([event.kind async for event in self.backend.stream(message)],
                             ["status", "approval_requested"])
        first, second = self.terminal.stops
        self.assertIsNot(first, second)
        self.assertFalse(first.is_set() or second.is_set())
        self.assertFalse(self.terminal.woken.is_set())
        await self.backend.close()

    async def test_exit_waits_for_worker_and_rejects_late_turn(self):
        stream = await self.start("ordinary")
        close = asyncio.gather(self.backend.close(), self.backend.close())
        await self.check_wait(close, "ordinary")
        await close
        await stream.aclose()
        self.assertEqual(self.terminal.trace, ["ordinary", "cancel", "finished", "closed"])
        self.assertEqual([item async for item in self.backend.stream("late")], [])

    async def blocked_snapshot(self, owner):
        started = asyncio.Event()
        release = Event()
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()

        def read():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("snapshot barrier")
            owner.trace.append("read")
            return {"thread_id": "original"}

        with patch.object(owner, "client_status_snapshot", side_effect=read):
            task = asyncio.create_task(self.backend.status_snapshot())
            await asyncio.wait_for(started.wait(), 2)
        return task, release

    async def test_close_waits_for_cancelled_snapshot_reader(self):
        task, release = await self.blocked_snapshot(self.terminal)
        try:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with patch.object(self.terminal, "client_status_snapshot", side_effect=ValueError("bad state")):
                with self.assertRaisesRegex(ValueError, "bad state"):
                    await self.backend.status_snapshot()
            close = asyncio.create_task(self.backend.close())
            while self.backend._closing_task is None:
                await asyncio.sleep(0)
            with patch.object(self.terminal, "client_status_snapshot", side_effect=AssertionError("late read")):
                self.assertEqual((await self.backend.status_snapshot())["thread_id"], "default")
            await asyncio.sleep(0)
            self.assertFalse(close.done())
            self.assertEqual(self.terminal.trace, [])
        finally:
            release.set()
        await asyncio.wait_for(close, 2)
        await self.backend.close()
        self.assertEqual(self.terminal.trace, ["read", "closed"])

    async def test_retired_snapshot_does_not_hold_new_terminal(self):
        old = await self.start("old")
        worker = self.backend._active_worker
        task, release = await self.blocked_snapshot(self.terminal)
        try:
            await self.backend.interrupt()
            self.terminal.release.set()
            await worker
            await old.aclose()
            replacement = WaitingTerminal()
            self.addCleanup(replacement.release.set)
            with patch.object(terminal, "AITerminal", return_value=replacement):
                new = await self.start("new")
            self.assertEqual(await self.backend.status_snapshot(), {})
            replacement.release.set()
            await self.backend.close()
            await new.aclose()
            self.assertEqual(replacement.trace[-1], "closed")
            self.assertNotIn("closed", self.terminal.trace)
        finally:
            release.set()
        self.assertEqual(await task, {"thread_id": "original"})
        self.assertEqual(self.terminal.trace[-2:], ["read", "closed"])

    async def test_cancel_approval_consumer(self):
        stream = await self.start("/approve")
        task = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        task.cancel()
        await self.check_wait(task, "/approve")
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.terminal.trace, ["/approve", "cancel", "finished", "closed"])

    async def test_textual_exit_drops_queue_before_close(self):
        app = AICTextualApp(self.backend)
        async with app.run_test() as pilot:
            composer = app.query_one(Composer)
            composer.load_text("ordinary")
            await pilot.press("enter")
            async with asyncio.timeout(3):
                while not self.terminal.stops:
                    await asyncio.sleep(0.01)
            app._enqueue_user_message("never")
            composer.load_text("/exit")
            exiting = asyncio.create_task(pilot.press("enter"))
            await self.check_wait(app._active_turn_task, "ordinary")
            await exiting
            self.assertTrue(app._client_closing)
            self.assertFalse(app._queue)
        self.assertEqual(self.terminal.trace, ["ordinary", "cancel", "finished", "closed"])

    async def test_textual_cancel_during_event_handler(self):
        app = AICTextualApp(self.backend)
        handling = asyncio.Event()

        async def handle(event):
            if event.kind == "approval_requested":
                handling.set()
                await asyncio.Event().wait()

        app._handle_client_event = handle
        async with app.run_test():
            task = asyncio.create_task(app._run_turn("ordinary"))
            await asyncio.wait_for(handling.wait(), 3)
            task.cancel()
            await self.check_wait(task, "ordinary")
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(self.terminal.trace, ["ordinary", "cancel", "finished", "closed"])

    async def test_esc_old_stream_cannot_close_new_turn(self):
        old = await self.start("old")
        old_worker = self.backend._active_worker
        await self.backend.interrupt()
        self.assertTrue(self.terminal.stops[0].is_set())
        self.assertTrue(self.terminal.woken.is_set())
        replacement = WaitingTerminal()
        self.addCleanup(replacement.release.set)
        with patch("ai_automate_contro.client.backend.INTERRUPT_GRACE_SECONDS", 0), \
                patch.object(terminal, "AITerminal", return_value=replacement):
            new = await self.start("new")
        self.assertEqual(self.backend.thread_id, "default-intervention-1")
        self.terminal.release.set()
        await old_worker
        await old.aclose()
        self.assertEqual(self.terminal.trace, ["old", "cancel", "finished", "closed"])
        self.assertFalse(replacement.stops[0].is_set())
        self.assertFalse(replacement.woken.is_set())
        new_worker = self.backend._active_worker
        await self.backend.interrupt()
        self.assertTrue(replacement.woken.is_set())
        replacement.release.set()
        await new_worker
        await new.aclose()


if __name__ == "__main__":
    unittest.main()
