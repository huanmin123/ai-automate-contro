"""Use offline SSE with the same browser and transport checks as the live probe."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
import probe_paged_orders as probe


class PagedOrders(unittest.TestCase):
    def run_case(self, mode):
        root = Path(self.enterContext(TemporaryDirectory())) / "batch"
        model = probe.ae.OfflineModel()

        def reply(body):
            messages = body["messages"]
            task = json.loads(messages[1]["content"])
            if len(messages) == 2 or mode == "repeat":
                return "query_orders", dict(batch=task["batch"])
            pages = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            if len(pages) == 1 and mode != "missing":
                return "next_page", dict(cursor=pages[0]["next"])
            rows = [dict(id=r["id"], amount=r["amount"]) for p in pages for r in p["rows"] if r["status"] == "settled"]
            if mode == "wrong":
                rows[0]["id"] = "wrong"
            amount = sum(r["amount"] for r in rows)
            delta = pages[-1].get("total", amount) - amount
            return json.dumps(dict(rows=rows, row_sum=amount, delta=delta,
                                   verdict="product_defect" if delta and mode != "false_pass" else "passed"))

        def send(client, request, **kwargs):
            self.assertFalse(kwargs["follow_redirects"])
            response = model.send(request, **kwargs)
            if mode == "cut":
                return httpx.Response(200, request=request, content=response.content.split(b"data: [DONE]")[0])
            return response

        model.reply = reply
        with patch.object(httpx.Client, "send", send):
            result = probe.probe("offline-paged-sentinel", root)
        self.assertEqual(result["ok"], mode == "ok", result)
        self.assertEqual(len(model.requests), dict(ok=6, repeat=2, missing=2, cut=1, wrong=3, false_pass=6)[mode])
        for folder in (p for p in root.iterdir() if p.is_dir()):
            nav = json.loads((folder / "navigation.json").read_bytes())
            self.assertLessEqual(sum("orders?batch=" in url for _, url in nav["requests"]), 1)
            self.assertEqual((folder / "orders.json").exists(), folder.name in result["cases"])

    def test_success(self):
        self.run_case("ok")

    def test_failures(self):
        for mode in ("repeat", "missing", "cut", "wrong", "false_pass"):
            with self.subTest(mode=mode):
                self.run_case(mode)

    def test_history(self):
        with TemporaryDirectory() as temp:
            trial = probe.Trial(Path(temp) / "trial", False, None)
            guard = probe.Transport("offline-sentinel", trial)
            guard.calls.append(dict(id="test", type="function", function=dict(name="query_orders", arguments="{}")))
            trial.pages.append(dict(rows=[], next="real"))
            body = dict(model=probe.live.MODEL, temperature=0.2, stream=True, tools=guard.schemas,
                        max_completion_tokens=probe.live.LIMIT,
                        messages=[dict(role="system", content=probe.PROMPT), dict(role="user", content=guard.task),
                                  dict(role="assistant", content=None, tool_calls=guard.calls),
                                  dict(role="tool", tool_call_id="test", content=probe.encode(trial.pages[0]))])
            guard.check_body(body)
            body["messages"][-1]["content"] = "forged"
            with self.assertRaises(probe.live.ProbeError):
                guard.check_body(body)


if __name__ == "__main__":
    unittest.main()
