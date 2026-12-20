"""Check the credential boundary without reaching a network."""
import json
from queue import Queue
import unittest
from unittest.mock import patch

import httpx

import probe_account_agent as probe


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.task = {"request": "synthetic"}
        self.key = "temporary-test-key"
        self.url = probe.BASE + "/chat/completions"
        self.sent = []

        def transport(client, request, **kwargs):
            self.sent.append((request.headers["Authorization"], kwargs["follow_redirects"]))
            return httpx.Response(200, content=b"data: [DONE]\n\n", headers={"untrusted": self.key})

        with patch.object(httpx.Client, "send", transport):
            self.guard = probe.AccountTransport(self.key, self.task, probe.ae._tools(Queue()))
        self.messages = [dict(role="system", content=probe.ae.PROMPT),
                         dict(role="user", content=json.dumps(self.task))]
        self.body = dict(messages=self.messages, model=probe.MODEL, max_completion_tokens=4096,
                         tools=self.guard.schemas, stream=True, temperature=0.2)

    def request(self, url=None, **changes):
        return httpx.Request("POST", url or self.url, json=self.body | changes,
                             headers={"Authorization": "Bearer placeholder"})

    def test_auth_only_during_send(self):
        request = self.request()
        response = self.guard.guarded(None, request)
        self.assertEqual(self.sent, [("Bearer " + self.key, False)])
        self.assertEqual(request.headers["Authorization"], "Bearer placeholder")
        self.assertNotIn("untrusted", response.headers)

    def test_reject_wrong_endpoint_model_payload_and_history(self):
        for changes in [dict(url=self.url + "/other"), dict(model="other"), dict(tools=[]),
                        dict(max_completion_tokens=5000), dict(stream_options={"include_usage": True}),
                        dict(messages=[]), dict(messages=self.messages + [dict(role="user", content="other")]),
                        dict(messages=self.messages + [dict(role="tool", content='{"seed":[]}')]),
                        dict(messages=self.messages + [dict(role="assistant", content=self.key)])]:
            with self.subTest(fields=list(changes)), self.assertRaises(probe.ProbeError):
                self.guard.guarded(None, self.request(**changes))
        self.assertEqual(self.sent, [])

    def test_sdk_choice_selection_cannot_bypass_split_checks(self):
        def frame(part, tool):
            delta = dict(content=part)
            if tool:
                delta = dict(tool_calls=[dict(index=0, function=dict(arguments=part))])
            return dict(choices=[dict(index=0, delta=delta)])

        for tool in (True, False):
            for kind in ("multi", "nested", "skipped"):
                with self.subTest(tool=tool, kind=kind):
                    frames = [frame(r'{"value":"\u0074emp', tool), frame(self.key[4:] + '"}', tool)]
                    extra = frame("x", tool)
                    if kind == "multi":
                        frames[0]["choices"].append(extra["choices"][0] | {"index": 1})
                    elif kind == "nested":
                        frames[0] = dict(choices=[], chunk=frames[0])
                    else:
                        frames.insert(1, dict(extra, type="content.delta"))
                    data = "".join("data: " + json.dumps(item) + "\n\n" for item in frames)
                    with self.assertRaises(probe.ProbeError):
                        probe.check_stream(data.encode(), self.key)

    def test_call_identity_must_be_unambiguous(self):
        def encode(calls):
            choice = dict(index=0, delta=dict(tool_calls=calls))
            return "data: " + json.dumps(dict(choices=[choice])) + "\n\n"

        start = dict(index=0, id="c1", function=dict(name="submit_login", arguments=r'{"account":"\u0074emp'))
        other = dict(index=0, id="c2", function=dict(name="read_page", arguments="{}"))
        tail = dict(index=0, function=dict(arguments=self.key[4:] + '"}'))
        for part in (tail, tail | dict(id="c1")):
            for prefix in (encode([start, other]), encode([start]) + encode([other])):
                with self.subTest(prefix=prefix, tail=part.get("id")), self.assertRaises(probe.ProbeError):
                    probe.check_stream((prefix + encode([part])).encode(), self.key)
        valid = encode([start]) + encode([dict(index=0, function=dict(arguments='erature"}'))])
        probe.check_stream(valid.encode(), self.key)

    def test_split_tool_arguments(self):
        def chunk(part):
            call = dict(index=0, function=dict(arguments=part))
            return "data: " + json.dumps(dict(choices=[dict(index=0, delta=dict(tool_calls=[call]))])) + "\n\n"

        data = chunk(self.key[:6]) + chunk(self.key[6:])
        with self.assertRaises(probe.ProbeError):
            probe.check_stream(data.encode(), self.key)


if __name__ == "__main__":
    unittest.main()
