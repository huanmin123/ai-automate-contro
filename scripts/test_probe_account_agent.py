"""Offline integration checks for the account probe with intercepted HTTP and browser traffic."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import account_agent_eval as ae
import probe_account_agent as probe


CASES = ["baseline", "defect", "seed", "locators"]
PARTS = ("sentinel-01cf927a", "sentinel-f0b428c3")
KEY = "".join(PARTS)


def failed_response(kind, request):
    if kind == "exception":
        raise httpx.ReadError(KEY, request=request)
    if kind in (503, 302):
        return httpx.Response(kind, request=request, text=KEY, headers={"location": "https://redirect.invalid/"})
    if kind == "error":
        frames = [{"error": {"message": KEY, "type": "server_error"}}]
    else:
        head = dict(id="offline", object="chat.completion.chunk", created=1, model="offline")
        parts = PARTS
        if kind in ("escaped_text", "escaped_call"):
            value = ({"rows": [{"id": KEY, "amount": 1}], "verdict": "passed", "delta": 0}
                     if kind == "escaped_text" else dict(ae.ev.INPUTS, account=KEY))
            text = json.dumps(value).replace(KEY, r"\u0073" + KEY[1:])
            cut = text.index(r"\u00") + 4
            parts = text[:cut], text[cut:]
        frames = []
        for i, part in enumerate(parts):
            delta = dict(content=part)
            if kind == "escaped_call":
                call = dict(index=0, function=dict(arguments=part))
                if not i:
                    call.update(id="c1", type="function")
                    call["function"]["name"] = "submit_login"
                delta = dict(tool_calls=[call])
            frames.append(dict(head, choices=[dict(index=0, delta=delta, finish_reason=None)]))
        finish = "tool_calls" if kind == "escaped_call" else "stop"
        frames.append(dict(head, choices=[dict(index=0, delta={}, finish_reason=finish)]))
    data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
    return httpx.Response(200, request=request, content=data, headers={"content-type": "text/event-stream"})


class ProbeTests(unittest.TestCase):
    def run_probe(self, send, expected_calls, completed):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / "run"
        sessions = []
        requests = []
        output = StringIO()

        def keep_session(*args, **kwargs):
            folder = base / f"session-{len(sessions)}"
            folder.mkdir()
            sessions.append(folder)
            return nullcontext(str(folder))

        def transport(client, request, **kwargs):
            requests.append(request)
            return send(request, **kwargs)

        with patch.object(httpx.Client, "send", transport), \
                patch.object(probe, "TemporaryDirectory", keep_session), \
                redirect_stdout(output), redirect_stderr(output):
            report = probe.probe(KEY, root)

        self.assertEqual(len(requests), expected_calls, report)
        self.assertEqual(json.loads((root / "report.json").read_text(encoding="utf8")), report)
        self.assertEqual(list(report["groups"]), CASES[:completed])
        self.assertEqual(report["skipped"], CASES[completed:])
        self.assertEqual(len(sessions), completed)
        for folder in sessions:
            self.assertTrue(list(folder.rglob("ai-terminal-checkpoints.sqlite")))
        for part in PARTS:
            self.assertNotIn(part, output.getvalue())
            self.assertNotIn(part, json.dumps(report))
            for path in base.rglob("*"):
                if path.is_file():
                    self.assertFalse(part.encode() in path.read_bytes(), path)
        return report, root

    def test_four_independent_trials(self):
        model = ae.OfflineModel()
        report, _ = self.run_probe(model.send, 12, 4)
        self.assertTrue(report["ok"], report)
        for index, case in enumerate(CASES):
            trial, = report["groups"][case]
            self.assertTrue(trial["ok"])
            self.assertEqual(trial["score"]["delta"], int(case == "defect"))
            self.assertEqual(trial["verdict"], "product_defect" if case == "defect" else "passed")
            start = index * 3
            self.assertEqual([len(body["messages"]) for body in model.requests[start:start + 3]], [2, 4, 6])

    def test_missed_defect_stops_after_baseline(self):
        class Miss(ae.OfflineModel):
            def reply(self, body):
                reply = super().reply(body)
                if isinstance(reply, str):
                    return json.dumps(json.loads(reply) | {"verdict": "passed"})
                return reply

        report, _ = self.run_probe(Miss().send, 6, 2)
        self.assertFalse(report["ok"])
        self.assertTrue(report["groups"]["baseline"][0]["ok"])
        self.assertEqual(report["groups"]["defect"][0]["score"]["error"], "业务结论不符")

    def test_repeat_login_stops_before_second_post(self):
        class Repeat(ae.OfflineModel):
            def reply(self, body):
                return "submit_login", ae.ev.INPUTS.copy()

        report, root = self.run_probe(Repeat().send, 2, 1)
        self.assertFalse(report["ok"])
        posts, = root.rglob("posts.json")
        self.assertEqual(json.loads(posts.read_text(encoding="utf8")), [ae.ev.INPUTS])

    def test_six_request_ceiling(self):
        class Loop(ae.OfflineModel):
            def reply(self, body):
                return "read_page", {}

        report, _ = self.run_probe(Loop().send, 6, 1)
        self.assertFalse(report["ok"])

    def test_provider_failures_do_not_reach_output_or_checkpoints(self):
        expected = {503: "HTTP 503", 302: "HTTP 302", "error": "unsafe response",
                    "split_text": "unsafe response", "exception": "ReadError",
                    "escaped_text": "unsafe response", "escaped_call": "unsafe response"}
        for kind, reason in expected.items():
            with self.subTest(kind=kind):
                def send(request, **kwargs):
                    return failed_response(kind, request)

                report, _ = self.run_probe(send, 1, 1)
                self.assertFalse(report["ok"])
                trial = report["groups"]["baseline"][0]
                self.assertFalse(trial["ok"])
                self.assertIn(reason, trial["score"]["error"])


if __name__ == "__main__":
    unittest.main()
