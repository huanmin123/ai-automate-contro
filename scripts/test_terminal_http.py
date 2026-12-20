"""Offline checks for terminal-owned HTTP clients and deferred shutdown."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import ssl
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai import terminal_config
from ai_automate_contro.ai.run_turn import protected_turn
from ai_automate_contro.ai.terminal import AITerminal


class TerminalHTTP(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.service = dict(model="offline", api_key="local-only", base_url="http://127.0.0.1:1/v1",
                            timeout_seconds=13, max_retries=0)
        (self.root / "plans").mkdir()
        (self.root / "plans/config.json").write_text(
            json.dumps({"ai_services": {"default": self.service}}), encoding="utf8"
        )
        (self.root / "plan.config").write_text('{"default_ai_config_dir":"plans"}', encoding="utf8")
        self.enterContext(patch.dict(os.environ))
        for name in list(os.environ):
            if name.lower().endswith("_proxy") or name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
                del os.environ[name]
        os.environ.update(HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="localhost")

    def test_proxy_context_and_turn_close(self):
        with patch.object(ssl, "create_default_context", wraps=ssl.create_default_context) as load:
            agent = AITerminal(self.root)
        self.addCleanup(agent.close)
        self.assertEqual(load.call_count, 1)
        sync, asynchronous = agent.model.http_client, agent.model.http_async_client
        for client in (sync, asynchronous):
            self.assertEqual(client.timeout.read, 13)
            direct = client._transport_for_url(httpx.URL("https://localhost/"))
            proxy = client._transport_for_url(httpx.URL("https://offline.invalid/"))
            self.assertIsNot(direct, proxy)
            ctx = direct._pool._ssl_context
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertIs(proxy._pool._ssl_context, ctx)
        self.assertEqual(agent.model.root_client.max_retries, 0)

        @protected_turn
        def close_during_turn(terminal):
            terminal.close()
            self.assertFalse(sync.is_closed or asynchronous.is_closed)

        close_during_turn(agent)
        self.assertTrue(sync.is_closed and asynchronous.is_closed)

    def test_verification_deferred_close(self):
        async def check():
            agent = AITerminal(self.root)
            with agent._verification_lifetime(Event()):
                agent.close()
                self.assertFalse(agent.model.http_client.is_closed)
            await asyncio.sleep(0)
            self.assertTrue(agent.model.http_client.is_closed and agent.model.http_async_client.is_closed)
        asyncio.run(check())

    def test_construction_failure(self):
        owned = []

        def fail(**kw):
            owned.extend([kw["http_client"], kw["http_async_client"]])
            raise RuntimeError("construction failed")

        with patch.object(terminal_config, "ChatOpenAI", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "construction failed"):
                AITerminal(self.root)
        self.assertEqual(len(owned), 2)
        self.assertTrue(all(client.is_closed for client in owned))

    def test_certificate_environment(self):
        with ExitStack() as clients, patch.object(terminal_config, "ChatOpenAI"):
            os.environ["SSL_CERT_DIR"] = str(self.root)
            with patch.object(ssl, "create_default_context", wraps=ssl.create_default_context) as load:
                terminal_config.build_chat_model(self.service, clients=clients)
            load.assert_called_once_with(capath=str(self.root))
            os.environ["SSL_CERT_FILE"] = str(self.root / "missing.pem")
            with self.assertRaises(FileNotFoundError):
                terminal_config.build_chat_model(self.service, clients=clients)

    def test_leave_library_clients_alone(self):
        with ExitStack() as clients, patch.object(terminal_config, "ChatOpenAI") as model:
            terminal_config.build_chat_model(self.service)
            with patch.object(terminal_config, "getproxies", return_value={}):
                terminal_config.build_chat_model(self.service, clients=clients)
            os.environ["OPENAI_PROXY"] = "http://127.0.0.1:2"
            terminal_config.build_chat_model(self.service, clients=clients)
            for call in model.call_args_list:
                self.assertNotIn("http_client", call.kwargs)
                self.assertNotIn("http_async_client", call.kwargs)


if __name__ == "__main__":
    unittest.main()
