"""Offline Textual routing and rendering for interactive browser verification."""
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from ai_automate_contro.client.backend import (
    AITerminalBackend, CONFIRM_CURRENT_WAIT, FakeAgentBackend,
)
from ai_automate_contro.client.commands import client_command_suggestions, format_client_command_help
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, Composer, MessageBlock


async def submit(app, pilot, line):
    app.query_one(Composer).load_text(line)
    await pilot.press("enter")
    await pilot.pause()


class VerificationUI(unittest.IsolatedAsyncioTestCase):
    async def test_visible_command_and_original_line(self):
        self.assertEqual([item.name for item in client_command_suggestions("/ver")], ["verify"])
        self.assertIn("/verify confirm", format_client_command_help())
        received = []

        class Backend(FakeAgentBackend):
            async def stream(self, message):
                received.append(message)
                yield ClientEvent("system_output", text="收到")

        app = AICTextualApp(Backend())
        lines = ["/verify a b | [red]显示结果[/red]", "/verify confirm abc", " /verify confirm abc ",
                 "/verify confirm abc\n", "/verify cancel"]
        async with app.run_test() as pilot:
            for line in lines:
                await submit(app, pilot, line)
            self.assertEqual(received, lines)
            echoed = [b.render().plain for b in app.query(MessageBlock) if b.role == "user"]
            self.assertEqual(echoed, ["› " + line for line in lines])

    async def test_busy_and_active_wait(self):
        backend = FakeAgentBackend()
        backend.submit_during_turn = AsyncMock(return_value=True)
        backend.classify_active_turn_input = AsyncMock(return_value=CONFIRM_CURRENT_WAIT)
        app = AICTextualApp(backend)
        async with app.run_test() as pilot:
            app._busy = True
            await submit(app, pilot, "/verify plan | 内容")
            await app._handle_client_event(ClientEvent(
                "approval_requested", text="等待", data={"approval_kind": "active_wait"},
            ))
            for line in ("/verify confirm abc", " /verify cancel", "/verify cancel\n", "/verify cancel"):
                await submit(app, pilot, line)
            backend.submit_during_turn.assert_awaited_once_with("/verify cancel")
            backend.classify_active_turn_input.assert_not_awaited()
            self.assertFalse(app._queue)
            await submit(app, pilot, "继续")
            backend.classify_active_turn_input.assert_awaited_once()

    async def test_plain_output_and_authoritative_result(self):
        proposal = 'button[data-id="pay"] [red]原文[/red]\n' + "长" * 600 + "\n/verify confirm abc"
        result = "整轮验收 blocked\noutput/[case]/report.json"

        class Backend(FakeAgentBackend):
            async def stream(self, message):
                yield ClientEvent("system_output", text=proposal, data={"verification": "proposal"})
                yield ClientEvent("approval_requested", text="等待")
                yield ClientEvent("system_output", text=result, data={"verification": "result"})

        app = AICTextualApp(Backend())
        async with app.run_test() as pilot:
            await submit(app, pilot, "/verify confirm abc")
            blocks = list(app.query(MessageBlock))
            self.assertEqual([b.render().plain for b in blocks if b.role == "verification"], [proposal, result])
            self.assertNotIn("summary", [b.role for b in blocks])

    async def test_backend_cancel_never_falls_through(self):
        backend = AITerminalBackend(Path.cwd())
        terminal = backend._terminal = Mock()
        terminal.cancel_verification.side_effect = [True, False]
        self.assertTrue(await backend.submit_during_turn("/verify cancel"))
        self.assertFalse(await backend.submit_during_turn("/verify cancel"))
        self.assertFalse(await backend.submit_during_turn("/verify cancel "))
        self.assertEqual(terminal.cancel_verification.call_count, 2)
        terminal.can_handle_input_during_turn.assert_not_called()
        terminal.handle_input.assert_not_called()


if __name__ == "__main__":
    unittest.main()
