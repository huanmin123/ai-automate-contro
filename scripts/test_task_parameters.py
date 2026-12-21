"""Exercise controlled AI requests through the SDK with offline HTTP replies."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx
from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.context_budget import ContextWindowExceeded
from ai_automate_contro.ai.service import run_ai_task


class TaskParameters(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.end = None
        http = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.send), trust_env=False))
        self.enterContext(patch("ai_automate_contro.ai.service.OpenAI",
                                side_effect=lambda **kwargs: OpenAI(http_client=http, **kwargs)))

    def send(self, request):
        body = json.loads(request.content)
        self.sent.append(body)
        text = '{"ok":true}'
        if request.url.path.endswith("/responses"):
            result = {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}
            if self.end:
                result.update(status=self.end, error={"message": "provider detail"})
            return httpx.Response(200, request=request, json=result)
        finish = {"finish_reason": self.end} if self.end else {}
        if body.get("stream"):
            frames = [{"choices": [{"delta": {"content": text}}]}, {"choices": [{"delta": {}, **finish}]}]
            data = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  content=data + "data: [DONE]\n\n")
        return httpx.Response(200, request=request, json={"choices": [{"message": {"content": text}, **finish}]})

    def task(self, api, schema=None, **settings):
        config = dict(api=api, model="test", api_key="offline", base_url="https://offline.invalid/v1",
                      max_retries=0, **settings)
        return run_ai_task(service_name="test", service_config=config, task_type="connectivity",
                           input_value="probe", instruction="", schema=schema or {"type": "object"})

    def test_parameters_and_missing_finish(self):
        for api, limit, effort in [("chat_completions", "max_completion_tokens", "reasoning_effort"),
                                   ("responses", "max_output_tokens", "reasoning")]:
            with self.subTest(api=api):
                self.assertEqual(self.task(api).parsed, {"ok": True})
                self.assertEqual(self.sent[-1][limit], 4096)
                self.assertNotIn(effort, self.sent[-1])
                self.task(api, max_output_tokens=512, reasoning_effort="high", stream=api == "chat_completions")
                self.assertEqual(self.sent[-1][limit], 512)
                self.assertEqual(self.sent[-1][effort], "high" if api == "chat_completions" else {"effort": "high"})
                self.assertNotIn("temperature", self.sent[-1])
                self.task(api, temperature=0, reasoning_effort="none")
                self.assertEqual(self.sent[-1]["temperature"], 0)

    def test_format_counts_toward_window(self):
        for api in ("chat_completions", "responses"):
            with self.subTest(api=api):
                settings = dict(schema={"type": "object", "description": "x" * 4000},
                                context_window_tokens=1700, max_output_tokens=100)
                self.task(api, response_format="plain", **settings)
                count = len(self.sent)
                with self.assertRaises(ContextWindowExceeded):
                    self.task(api, **settings)
                self.assertEqual(len(self.sent), count)

    def test_valid_json_with_failed_finish(self):
        for stream in (False, True):
            for self.end in ("length", "content_filter"):
                with self.subTest(stream=stream, reason=self.end), self.assertRaisesRegex(ValueError, self.end):
                    self.task("chat_completions", stream=stream)
        for self.end in ("failed", "incomplete"):
            with self.subTest(status=self.end), self.assertRaisesRegex(ValueError, "provider detail") as failure:
                self.task("responses")
            self.assertIn(self.end, str(failure.exception))


if __name__ == "__main__":
    unittest.main()
