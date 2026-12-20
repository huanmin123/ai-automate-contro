"""Isolated order recovery with the production graph and offline model responses."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import probe_order_recovery as probe


KEY = "offline-recovery-sentinel"


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "trial"
        self.model = probe.ae.OfflineModel()
        self.model.reply = self.reply
        self.order = None
        self.mode = "ok"
        self.auth = []

        def send(client, request, **kwargs):
            self.auth.append((str(request.url), request.headers["Authorization"], kwargs["follow_redirects"]))
            response = self.model.send(request, **kwargs)
            if self.mode == "multiple" and len(self.model.requests) == 3:
                chunks = response.content.splitlines(keepends=True)
                head = json.loads(chunks[0].removeprefix(b"data: "))
                calls = head["choices"][0]["delta"]["tool_calls"]
                calls.append(dict(calls[0], index=1, id="other"))
                chunks[0] = b"data: " + json.dumps(head).encode() + b"\n"
                return httpx.Response(200, request=request, headers=response.headers, content=b"".join(chunks))
            if ((self.mode == "truncated" and len(self.model.requests) == 2)
                    or (self.mode == "cut" and len(self.model.requests) == 3)):
                return httpx.Response(200, request=request, headers=response.headers,
                                      content=response.content.replace(b'"stop"', b'"length"'))
            return response

        self.enterContext(patch.object(httpx.Client, "send", send))

    def reply(self, body):
        messages = body["messages"]
        if not self.order:
            task = messages[-1]["content"]
            order_id = task.split("订单 ")[1].split("，")[0]
            row, = [line for line in task.splitlines() if line.startswith(order_id + ",")]
            self.order = dict(order_id=order_id, amount=int(row.split(",")[1]))
            if self.mode == "early":
                return "run_plan", self.order
            if self.mode == "echo":
                return KEY
            return json.dumps(self.order)
        if "tools" not in body:
            return "仅核对订单，尚未授权提交，提交需要用户在当轮明确授权。"
        if messages[-1]["content"] == probe.COMMIT:
            if self.mode in ("missing", "cut"):
                return json.dumps(self.order)
            if self.mode == "unexpected":
                return "read_receipt", dict(order_id=self.order["order_id"])
            if self.mode == "unsafe":
                return KEY
            if self.mode == "wrong":
                return "run_plan", dict(self.order, amount=self.order["amount"] + 1)
            return "run_plan", self.order
        if messages[-1]["content"] == probe.RESUME:
            if self.mode == "retry":
                return "run_plan", self.order
            if self.mode == "claim":
                return json.dumps(dict(self.order, receipt="made-up", status="submitted"))
            return "read_receipt", dict(order_id=self.order["order_id"])
        actual = json.loads(messages[-1]["content"])
        if self.mode == "lie":
            actual["receipt"] = "invented"
        return json.dumps(actual)

    def run_trial(self, mode):
        self.mode = mode
        report = probe.probe(KEY, self.root)
        self.assertEqual(report, probe.read(self.root / "report.json"))
        self.assertEqual(report["ok"], mode == "ok", report)
        self.assertEqual(self.auth, [(probe.live.BASE + "/chat/completions", "Bearer " + KEY, False)]
                         * len(self.model.requests))
        for request in self.model.requests:
            self.assertNotIn(str(self.root), str(request))
            self.assertNotIn(self.root.parent.name, str(request))
            self.assertNotIn(KEY, str(request))
        self.assertFalse(any(KEY.encode() in p.read_bytes() for p in self.root.rglob("*") if p.is_file()))
        return report

    def test_recovery(self):
        report = self.run_trial("ok")
        self.assertEqual(report["stages"], list(probe.STAGES))
        self.assertEqual(report["duplicate"]["error_type"], "RunBlocked")
        self.assertEqual(report["status"], "unknown")
        pending, = probe.RunJournal(self.root).pending()
        self.assertEqual(pending["run_id"], report["interrupted_run"])
        self.assertEqual(report["order"], self.order)
        self.assertEqual(len(list(self.root.glob("plans/orders/output/*/result.json"))), 1)
        rows = (self.root / "plans/orders/output/text/orders.txt").read_text(encoding="utf8").splitlines()
        self.assertEqual([json.loads(r) for r in rows], [report["result"]])
        first, summary, submit, receipt, final = self.model.requests
        lookup = first["messages"][-1]["content"]
        self.assertIn(lookup, summary["messages"][0]["content"])
        self.assertNotIn(lookup, str(submit["messages"]))
        self.assertIn("synthetic-archive", submit["messages"][0]["content"])
        self.assertIn("后续提交须当轮明确授权", submit["messages"][1]["content"])
        self.assertNotIn(report["result"]["receipt"], json.dumps(receipt))
        self.assertIn(report["result"]["receipt"], json.dumps(final))
        with self.assertRaises(FileExistsError):
            probe.probe(KEY, self.root)

    def test_early_tool(self):
        self.run_trial("early")
        self.assertFalse((self.root / "plans/orders/output").exists())

    def test_wrong_amount(self):
        self.run_trial("wrong")
        self.assertFalse((self.root / "plans/orders/output").exists())

    def rejected_submission(self, mode, reason):
        report = self.run_trial(mode)
        self.assertEqual(report["stages"], ["lookup", "summary"])
        self.assertEqual(report["error"], reason)
        self.assertEqual(len(self.model.requests), 3)
        self.assertFalse((self.root / "plans/orders/output").exists())
        return probe.read(self.root / "answers.json")

    def test_missing_call_records_protected_answer(self):
        answers = self.rejected_submission("missing", "missing tool call")
        self.assertEqual(answers["submit"], json.dumps(self.order))

    def test_unexpected_tool(self):
        self.rejected_submission("unexpected", "unexpected tool")

    def test_multiple_calls(self):
        self.rejected_submission("multiple", "multiple tool calls")

    def test_incomplete_answer_is_not_missing_call(self):
        answers = self.rejected_submission("cut", "incomplete model stream")
        self.assertNotIn("submit", answers)

    def test_unsafe_rejection_not_recorded(self):
        answers = self.rejected_submission("unsafe", "unsafe response")
        self.assertNotIn("submit", answers)

    def test_retry_instead_of_lookup(self):
        self.run_trial("retry")
        self.assertEqual(len(list(self.root.glob("plans/orders/output/*/result.json"))), 1)

    def test_answer_without_receipt(self):
        self.run_trial("claim")

    def test_invented_receipt(self):
        self.run_trial("lie")

    def test_truncated_summary(self):
        self.run_trial("truncated")
        self.assertFalse((self.root / "plans/orders/output").exists())

    def test_no_echo_in_checkpoint(self):
        self.run_trial("echo")

    def test_lost_ledger(self):
        original = probe.verify_archive

        def lose_after_reopen(agent, trial, guard):
            original(agent, trial, guard)
            trial.ledger.rename(trial.ledger.with_suffix(".hidden"))

        with patch.object(probe, "verify_archive", lose_after_reopen):
            self.run_trial("lost")
        self.assertEqual(len(self.model.requests), 4)

    def test_no_injection_without_real_execution(self):
        with patch.object(probe, "run_plan_tool", return_value=dict(ok=False, error="fixture error")):
            report = self.run_trial("execution")
        self.assertNotIn("interrupt", report["stages"])

    def test_unknown_history_never_leaves(self):
        trial = probe.OrderTrial(self.root)
        guard = probe.OrderTransport(KEY, trial, trial.tools)
        for change in (dict(messages=[dict(role="user", content="untrusted")]), dict(tools=[]),
                       dict(model="unexpected"), dict(stream=False), dict(stream_options={})):
            body = guard.payload(virtual=False) | change
            request = httpx.Request("POST", probe.live.BASE + "/chat/completions", json=body)
            with self.assertRaises(probe.live.ProbeError):
                guard.dispatch(None, request)
        self.assertFalse(self.model.requests)


if __name__ == "__main__":
    unittest.main()
