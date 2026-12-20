"""Offline checks of the one-request probe, including transport and dispatch stops."""
import json
import unittest
from unittest.mock import patch

import httpx

import probe_tool_selection as probe
import test_work_plan_progress as progress


SELECT = ("select_tool_groups", {"groups": ["schedule"]})


class ProbeTests(unittest.TestCase):
    def run_probe(self, reply):
        fixture = progress.WorkPlanProgress()
        fixture.sent, fixture.replies = [], [reply]
        def transport(client, request, **kwargs):
            self.assertFalse(kwargs["follow_redirects"])
            return fixture.send(request)
        with patch.object(httpx.Client, "send", transport), \
                patch.object(probe, "deny_graph_tools", side_effect=AssertionError("unexpected dispatch")) as dispatch:
            result = probe.probe("offline-only")
            dispatch.assert_not_called()
        self.assertEqual(len(fixture.sent), 1, result)
        self.assertEqual(result["requests"], 1)
        self.assertEqual(fixture.sent[0]["max_completion_tokens"], 512)
        self.assertNotIn("offline-only", json.dumps(result))
        return result, fixture.sent[0]

    def test_one_call_and_stop(self):
        result, _ = self.run_probe(SELECT)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["groups"], ["schedule"])
        self.assertEqual(set(result), {"ok", "model", "requests", "output_limit", "http_status", "groups", "seconds"})

    def test_no_execution_of_batch_other_tools_invalid_or_text(self):
        for reply in ([SELECT, ("list_schedules", {})], ("list_schedules", {}),
                      ("select_tool_groups", {"groups": ["schedule", "schedule"]}), "no tools"):
            with self.subTest(reply=reply):
                result, _ = self.run_probe(reply)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["groups"])

    def test_error_not_retried(self):
        result, _ = self.run_probe(503)
        self.assertFalse(result["ok"])
        self.assertEqual(result["http_status"], 503)
        self.assertEqual(result["error_type"], "InternalServerError")

    def test_guard_rejects_bad_endpoint_history_limit_model_and_second_request(self):
        _, body = self.run_probe(SELECT)
        url = probe.BASE + "/chat/completions"
        sent = []
        def transport(client, request, **kwargs):
            sent.append(request)
            return httpx.Response(302, headers={"location": "https://invalid.example/"})
        guarded = probe.guarded_send(transport, {"requests": 0})
        for target, changes in [(url + "/other", {}), (url, {"messages": []}),
                                (url, {"max_completion_tokens": 513}), (url, {"model": "other"})]:
            with self.assertRaises(ValueError):
                guarded(None, httpx.Request("POST", target, json=body | changes))
        self.assertFalse(sent)
        good = httpx.Request("POST", url, json=body)
        guarded(None, good)
        with self.assertRaises(ValueError):
            guarded(None, good)
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
