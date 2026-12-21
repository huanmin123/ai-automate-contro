"""Offline checks for the paired attribution probe."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx

import probe_diagnosis_prompt as p


def reply(finish="stop", **changes):
    message = dict(role="assistant", content="回答") | changes
    return dict(choices=[dict(index=0, finish_reason=finish, message=message)])


class PromptTests(unittest.TestCase):
    def test_pairs(self):
        pairs = list(p.schedule())
        self.assertEqual(len(set(pairs)), 16)
        for i in range(0, 16, 2):
            label, arm = pairs[i]
            self.assertEqual(label, pairs[i + 1][0])
            self.assertNotEqual(arm, pairs[i + 1][1])
            self.assertNotEqual(arm, pairs[(i + 8) % 16][1])
        for case, order in p.ORDERS.items():
            original = p.request_body(case, "baseline")
            candidate = p.request_body(case, "candidate")
            self.assertNotIn("tools", original)
            system, task = candidate["messages"]
            self.assertEqual(system["content"].count(p.GUIDE), 1)
            system["content"] = system["content"].replace("\n" + p.GUIDE, "")
            self.assertEqual(original, candidate)
            self.assertEqual(original["messages"][0]["content"], p.terminal.build_system_prompt())
            lines = task["content"].splitlines()[1:]
            self.assertEqual([s for s in lines if s in (p.CLICK, p.FILL)], order)
            self.assertEqual("重置" in task["content"], case == "control")

    def test_incomplete(self):
        self.assertEqual(p.answer(reply()), "回答")
        for data in [reply("length"), reply(content=""), reply(role="tool"), reply(refusal="no"),
                     reply(tool_calls=[{}]), reply(function_call={"name": "x"}), reply() | {"error": {}},
                     dict(choices=reply()["choices"] * 2), dict(choices=[])]:
            with self.assertRaises(ValueError):
                p.answer(data)

    def test_transport(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            calls = []

            def respond(request):
                self.assertEqual(str(request.url), p.BASE + "/chat/completions")
                label, arm = list(p.schedule())[len(calls)]
                calls.append(root / label / arm)
                saved = (calls[-1] / "request.json").read_text("utf8")
                self.assertNotIn("fake-key", saved)
                self.assertEqual(json.loads(saved), json.loads(request.content))
                if len(calls) == 1:
                    return httpx.Response(307, headers={"Location": "https://example.invalid/"})
                if len(calls) == 2:
                    raise httpx.ConnectError("offline")
                return httpx.Response(200, json=reply())

            with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
                self.assertFalse(p.run(root, "fake-key", client))
            self.assertEqual(len(calls), 16)
            for i, path in enumerate(calls):
                self.assertTrue((path / ("failure.json" if i < 2 else "answer.json")).exists())


if __name__ == "__main__":
    unittest.main()
