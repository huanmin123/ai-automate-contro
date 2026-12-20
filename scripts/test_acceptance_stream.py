"""Transport completed normally, but was the final model response complete?"""
import json
import unittest
from unittest.mock import patch

import httpx
import test_acceptance_browser as browser
import test_acceptance_guard as guard
import test_terminal_requests as offline
from ai_automate_contro.ai import response_frames


def change(response, mutate):
    frames = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    mutate(frames)
    raw = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
    return httpx.Response(200, request=response.request, headers={"content-type": "text/event-stream"},
                          content=raw + "data: [DONE]\n\n")


class ToolStream(unittest.TestCase):
    setUp = guard.AcceptanceGuard.setUp
    terminal = guard.AcceptanceGuard.terminal
    blocked = guard.AcceptanceGuard.blocked

    def send(self, request, **kwargs):
        is_run = self.replies[0] == self.run_call
        response = offline.TerminalRequests.send(self, request, **kwargs)
        if not is_run:
            return response

        def mutate(frames):
            call = frames[0]["choices"][0]["delta"]["tool_calls"][0]
            function = call["function"]
            args = function["arguments"]
            if self.mode == "truncated":
                function["arguments"] = args[:-1] + ', "variable_overrides":'
            elif self.mode == "brace":
                function["arguments"] = args[:-1]
            elif self.mode == "duplicate":
                function["arguments"] = '{"plan_path":"wrong",' + args[1:]
            elif self.mode == "length":
                frames[1]["choices"][0]["finish_reason"] = "length"
            elif self.mode == "missing":
                frames.pop(1)
            elif self.mode == "split":
                function["arguments"] = args[:5]
                tail = dict(index=0, function=dict(arguments=args[5:]))
                frames[1]["choices"][0]["delta"] = {"tool_calls": [tail]}
                del frames[2:]

        return change(response, mutate)

    def test_invalid_stream(self):
        for mode in ("truncated", "brace", "duplicate", "length", "missing"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.sent.clear()
                self.blocked(self.review, self.run_call)

    def test_split_without_usage_after_retry(self):
        self.mode = "split"
        self.replies = [self.review, 503, self.run_call, "ok"]
        result = self.terminal().ask_once(guard.TASK, acceptance_file=self.path)
        self.assertIsNotNone(result["acceptance"]["run_id"], result)
        self.assertEqual(result["acceptance"]["verdict"], "insufficient_evidence")
        self.assertEqual(len(self.sent), 4)

    def test_unobservable(self):
        with patch.object(response_frames._Frames, "observe", side_effect=RuntimeError("broken observer")):
            self.blocked(self.review)


class FinalStream(unittest.TestCase):
    setUp = browser.AcceptanceBrowser.setUp
    prepare = browser.AcceptanceBrowser.prepare
    ask = browser.AcceptanceBrowser.ask

    def send(self, request, **kwargs):
        response = offline.TerminalRequests.send(self, request, **kwargs)
        if self.replies:
            return response
        return change(response, lambda frames: frames.pop(1))

    def test_no_finish_after_passed_snapshot(self):
        final = self.ask()["acceptance"]
        path, = self.plan_path.parent.glob("output/*/acceptance.json")
        self.assertEqual(json.loads(path.read_bytes())["verdict"], "passed")
        self.assertEqual(final["verdict"], "blocked")


if __name__ == "__main__":
    unittest.main()
