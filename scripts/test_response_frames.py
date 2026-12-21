"""Check isolation and fail-closed verification without making network requests."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.response_frames import observe_response
from ai_automate_contro.ai.run_turn import StreamEnd


class ResponseFrames(unittest.TestCase):
    def test_attempt_checks_are_local_even_without_stream_observer(self):
        barrier = Barrier(2, timeout=5)
        sent = []

        def respond(request):
            user = json.loads(request.content)["user"]
            sent.append(user)
            return httpx.Response(200, json={"id": user, "choices": []})

        client = OpenAI(api_key="offline", base_url="http://offline.invalid/v1",
                        http_client=httpx.Client(transport=httpx.MockTransport(respond)))
        self.addCleanup(client.close)

        def run(user):
            def check():
                barrier.wait()
                if user == "cancelled":
                    raise RuntimeError("cancelled before send")

            with observe_response(client, None, before_attempt=check):
                client.chat.completions.create(model="test", messages=[], user=user)
            return user

        with ThreadPoolExecutor(2) as pool:
            cancelled = pool.submit(run, "cancelled")
            active = pool.submit(run, "active")
            with self.assertRaisesRegex(RuntimeError, "cancelled before send"):
                cancelled.result()
            self.assertEqual(active.result(), "active")
        self.assertEqual(sent, ["active"])

    def test_shared_sdk_instance(self):
        barrier = Barrier(2, timeout=5)

        def respond(request):
            barrier.wait()
            user = json.loads(request.content)["user"]
            return httpx.Response(200, json={"id": user, "choices": []})

        client = OpenAI(api_key="offline", base_url="http://offline.invalid/v1",
                        http_client=httpx.Client(transport=httpx.MockTransport(respond)))
        self.addCleanup(client.close)

        def run(user):
            seen = []
            observer = SimpleNamespace(observe=lambda attempt, data: seen.append(data["id"]))
            with observe_response(client, observer):
                client.chat.completions.create(model="test", messages=[], user=user)
            return seen

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(run, ("first", "second"))), [["first"], ["second"]])

    def test_partial_install_does_not_stack(self):
        class Limited:
            def _prepare_request(self):
                return "ready"

            @property
            def _process_response_data(self):
                return lambda **kwargs: kwargs["data"]

        client = Limited()
        for _ in range(2):
            with self.assertRaises(AttributeError), observe_response(client, StreamEnd()):
                self.fail("Cannot verify without both hooks")
            self.assertEqual(client._prepare_request(), "ready")
            self.assertFalse(hasattr(client._prepare_request.__wrapped__, "_aic_frames"))

    def test_observer_error_before_valid_stop(self):
        client = SimpleNamespace(_prepare_request=lambda: None, _process_response_data=lambda **kw: kw["data"])
        stream = StreamEnd()
        with observe_response(client, stream):
            client._prepare_request()
            with patch.object(stream, "observe", side_effect=ValueError("lost frame")):
                client._process_response_data(data={})
            client._process_response_data(data={"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        with self.assertRaisesRegex(ValueError, "lost frame"):
            stream.verify(None)


if __name__ == "__main__":
    unittest.main()
