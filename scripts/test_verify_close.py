"""Offline verification shutdown across the Textual client and real terminal worker."""
import asyncio
import json
import unittest
from unittest.mock import patch

import test_verify_terminal as fixture
from ai_automate_contro.client.backend import AITerminalBackend
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


class VerifyClose(unittest.TestCase):
    prepare = fixture.VerifyTerminal.prepare
    send = fixture.VerifyTerminal.send
    turn = fixture.VerifyTerminal.turn

    def setUp(self):
        fixture.VerifyTerminal.setUp(self)
        self.plan["steps"].insert(0, dict(
            action="trigger", type="interval", every_seconds=1, run_immediately=True,
            max_runs=1, on_error="stop_trigger", steps=[dict(action="manual_confirm", prompt="确认")],
        ))
        self.command = fixture.VerifyTerminal.proposal(self)
        self.backend = AITerminalBackend(self.root)
        self.backend._terminal = self.agent
        self.events = []
        run_turn = self.agent.run_event_turn

        def observe(line, sink, **kwargs):
            def capture(event):
                if event.kind == "context_updated":
                    # Probe the worker's checkpoint after client_status_snapshot returns.
                    self.agent._checkpoint_connection.execute("SELECT 1").fetchone()
                self.events.append(event)
                sink(event)

            return run_turn(line, capture, **kwargs)

        self.turns = self.enterContext(patch.object(self.agent, "run_event_turn", side_effect=observe))

    async def check_closed(self, worker, wait):
        self.assertTrue(wait.event.is_set())
        self.assertTrue(worker.done())
        worker.result()
        self.assertIsNone(self.agent._checkpoint_connection)
        await asyncio.gather(self.backend.close(), self.backend.close())
        self.turns.assert_called_once()
        self.assertEqual(self.turns.call_args.args[0], self.command)
        done, status = self.events[-2:]
        self.assertEqual((done.kind, done.data.get("phase"), done.data.get("source_kind")),
                         ("activity", "done", "turn"))
        self.assertEqual(status.kind, "context_updated")
        self.assertEqual(self.replies, ["验收通过"])
        result, = self.plan_path.parent.glob("output/*/result.json")
        self.assertEqual(json.loads(result.read_bytes())["status"], "stopped")
        events = result.with_name("events.jsonl").read_text(encoding="utf8")
        self.assertNotIn("open_browser", events)
        self.assertNotIn("navigate", events)

    async def client_close(self, command):
        app = AICTextualApp(self.backend)
        async with app.run_test() as pilot:
            app.query_one(Composer).load_text(self.command)
            await pilot.press("enter")
            while not app._has_active_wait():
                await asyncio.sleep(0.02)
            wait = self.agent._current_ai_confirmation()
            worker = self.backend._active_worker
            app._enqueue_user_message("退出后不得执行")
            if command:
                app.query_one(Composer).load_text("/exit")
                await pilot.press("enter")
                self.assertTrue(app._client_closing)
        self.assertFalse(app._queue)
        await self.check_closed(worker, wait)

    async def cancel_consumer(self):
        ready = asyncio.Event()

        async def consume():
            async for event in self.backend.stream(self.command):
                if event.kind == "approval_requested":
                    ready.set()

        task = asyncio.create_task(consume())
        await ready.wait()
        wait = self.agent._current_ai_confirmation()
        worker = self.backend._active_worker
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.check_closed(worker, wait)

    def run_case(self, scenario):
        async def bounded():
            # Release manual confirmation even if a regression strands the consumer in close().
            timer = asyncio.get_running_loop().call_later(25, self.agent.cancel_verification)
            try:
                await asyncio.wait_for(scenario, 20)
            finally:
                timer.cancel()
                self.agent.cancel_verification()
                await asyncio.wait_for(self.backend.close(), 5)

        asyncio.run(bounded())

    def test_exit(self):
        self.run_case(self.client_close(True))

    def test_unmount(self):
        self.run_case(self.client_close(False))

    def test_cancel_consumer(self):
        self.run_case(self.cancel_consumer())


if __name__ == "__main__":
    unittest.main()
