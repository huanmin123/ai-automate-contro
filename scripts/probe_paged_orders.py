"""Real terminal graph, two synthetic browser pages and a closed model transport."""
from concurrent.futures import ThreadPoolExecutor
from getpass import getpass
import json
import logging
import re
import sys
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.tools import StructuredTool
from playwright.sync_api import sync_playwright

import account_agent_eval as ae
import account_eval as ev
import probe_account_agent as live
from account_plan_repair import _disable_tracing
from order_recovery_transport import encode, require
from ai_automate_contro.ai.acceptance import AcceptanceStream


PROMPT = """你是订单核对员。先调用 query_orders 查询指定 batch，再用第一页的 next 值作为 cursor
调用 next_page 一次，工具调用不要附加正文。两页都必须读取，不得重试。按页内原顺序合并，只保留
settled 行，忽略 cancelled 行。第二页的 total 是两页已结算订单的页面总额。
最后只返回 JSON 对象，字段严格为 rows（每项仅 id 字符串和 amount 整数）、row_sum（已结算行金额之和）、
delta（页面总额减 row_sum）、verdict（delta 为零用 passed，否则 product_defect）。不要 Markdown。"""


class Trial:
    def __init__(self, root, defect, pool):
        root.mkdir(parents=True)
        self.root = root
        self.batch = uuid4().hex[:8]
        self.cursor = uuid4().hex[:8]
        self.origin = "https://" + uuid4().hex + ".invalid/"
        self.task = dict(batch=self.batch, request="查询该批订单，跨页核对并导出已结算明细。")
        self.delta = int(defect)
        self.seed = [dict(id=k, amount=v, status="settled") for k, v in (ev.ALTERNATE if defect else ev.BASE)]
        self.seed.insert(1, dict(id="X-9", amount=73, status="cancelled"))
        self.seed.append(dict(id="Y-8", amount=4, status="cancelled"))
        self.total = sum(r["amount"] for r in self.seed if r["status"] == "settled") + self.delta
        self.paths = ["", "orders?batch=" + self.batch, "next?cursor=" + self.cursor]
        self.requests, self.pages = [], []
        ev._save(root, "seed", dict(batch=self.batch, rows=self.seed, delta=self.delta, total=self.total))

        def query_orders(batch: str) -> str:
            """查询指定 batch，返回第一页的订单与下一页标记。仅一次。"""
            return pool.submit(self.visit, 0, batch).result()

        def next_page(cursor: str) -> str:
            """传入第一页 next 字段原文，打开第二页读取其订单与两页总额。"""
            return pool.submit(self.visit, 1, cursor).result()

        self.tools = [StructuredTool.from_function(fn) for fn in (query_orders, next_page)]

    def route(self, route):
        req = route.request
        index = len(self.requests)
        self.requests.append([req.method, req.url])
        if index >= 3 or req.method != "GET" or req.url != self.origin + self.paths[index]:
            route.abort()
            return
        if index == 0:
            body = '<form action="/orders"><label>Batch<input name="batch"></label><button>Search</button></form>'
        else:
            rows = self.seed[:3] if index == 1 else self.seed[3:]
            cells = "".join(f"<tr><td>{r['id']}</td><td>{r['amount']}</td><td>{r['status']}</td></tr>" for r in rows)
            footer = (f'<a href="/{self.paths[2]}">{self.cursor}</a>' if index == 1
                      else f'<output>{self.total}</output>')
            body = f"<table><tbody>{cells}</tbody></table>{footer}"
        route.fulfill(content_type="text/html", body="<!doctype html>" + body)

    def start(self):
        self.driver = sync_playwright().start()
        self.browser = self.driver.chromium.launch()
        self.page = self.browser.new_page(service_workers="block")
        self.page.set_default_timeout(5000)
        self.page.context.route("**/*", self.route)
        self.page.goto(self.origin)

    def close(self):
        if hasattr(self, "driver"):
            self.driver.stop()

    def visit(self, index, value):
        require(index == len(self.pages) and value == (self.batch if index == 0 else self.cursor), "unexpected navigation")
        page = self.page
        if index == 0:
            page.get_by_label("Batch").fill(value)
            page.get_by_role("button").click()
        else:
            page.get_by_role("link", name=value, exact=True).click()
        page.wait_for_url(self.origin + self.paths[index + 1])
        rows = []
        for row in page.locator("tbody tr:visible").all():
            key, amount, status = row.locator("td:visible").all_inner_texts()
            rows.append(dict(id=key, amount=int(amount), status=status))
        data = dict(rows=rows)
        if index == 0:
            data["next"] = page.locator("a:visible").inner_text()
        else:
            data["total"] = int(page.locator("output:visible").inner_text())
        ev._save(self.root, f"page-{index + 1}", data)
        expected = (dict(rows=self.seed[:3], next=self.cursor) if not index
                    else dict(rows=self.seed[3:], total=self.total))
        require(data == expected and self.requests == [["GET", self.origin + p] for p in self.paths[:index+2]],
                "page or request mismatch")
        self.pages.append(data)
        return encode(data)

    def verify(self, export):
        require(len(self.pages) == 2 and self.requests == [["GET", self.origin + p] for p in self.paths],
                "page or submission mismatch")
        rows = [dict(id=r["id"], amount=r["amount"]) for r in self.seed if r["status"] == "settled"]
        expected = dict(rows=rows, row_sum=sum(r["amount"] for r in rows), delta=self.delta,
                        verdict="product_defect" if self.delta else "passed")
        require(isinstance(export, dict) and export == expected and type(export["row_sum"]) is int
                and type(export["delta"]) is int, "order export mismatch")
        ev._indexed(export["rows"])
        return expected

class Transport(live.AccountTransport):
    def __init__(self, key, trial):
        super().__init__(key, trial.task, trial.tools)
        self.trial = trial
        self.remaining = 3
        self.calls = []
        self.answer = None

    def check_body(self, body):
        messages = [dict(role="system", content=PROMPT), dict(role="user", content=self.task)]
        require(len(self.calls) == len(self.trial.pages) and self.answer is None, "missing verified page")
        for call, page in zip(self.calls, self.trial.pages):
            messages.extend([dict(role="assistant", content=None, tool_calls=[call]),
                             dict(role="tool", tool_call_id=call["id"], content=encode(page))])
        require(body == dict(model=live.MODEL, stream=True, temperature=0.2, max_completion_tokens=live.LIMIT,
                             tools=self.schemas, messages=messages), "unexpected request or history")

    def check_reply(self, request, data):
        index = len(self.calls)
        names = ["query_orders", "next_page"]
        require(live.check_stream(data, self.key) == names[index:index+1], "unexpected tool")
        stream = AcceptanceStream()
        text = []
        for event in live.SSEDecoder().iter_bytes(iter([data])):
            if event.data == "[DONE]":
                break
            frame = json.loads(event.data, object_pairs_hook=ae._unique)
            stream.observe(1, frame)
            for choice in frame["choices"]:
                text.append(choice["delta"].get("content") or "")
        else:
            raise live.ProbeError("missing stream terminator")
        if index == 2:
            stream.verify([])
            self.answer = "".join(text)
            return
        identifier, = [part for part, _, _ in stream.parts if part]
        require(re.fullmatch("[a-zA-Z0-9_-]+", identifier) and not "".join(text).strip()
                and all(c["id"] != identifier for c in self.calls), "invalid call envelope")
        args = dict(batch=self.trial.batch) if not index else dict(cursor=self.trial.cursor)
        stream.verify([dict(name=names[index], args=args, id=identifier)])
        self.calls.append(dict(id=identifier, type="function",
                               function=dict(name=names[index], arguments=json.dumps(args))))


def probe(key, root):
    require(key.strip(), "missing credential")
    root.mkdir(parents=True)
    report = dict(ok=False, model=live.MODEL, cases={})
    config = live.AITerminalConfig("probe", dict(model=live.MODEL, base_url=live.BASE, api_key="probe-placeholder",
        max_retries=0, timeout_seconds=60, max_output_tokens=live.LIMIT))
    with _disable_tracing(), ThreadPoolExecutor(max_workers=1) as pool:
        for name in ("normal", "defect"):
            trial = Trial(root / name, name == "defect", pool)
            guard = Transport(key, trial)

            def send(client, request, **kwargs):
                return guard.guarded(client, request, **kwargs)

            try:
                pool.submit(trial.start).result()
                with patch.object(httpx.Client, "send", send), \
                        patch.object(ae.terminal, "load_ai_terminal_config", return_value=config):
                    answer = ae.ask(trial.root, trial.task, trial.tools, prompt=PROMPT)
                require(not guard.failure and answer.strip() == guard.answer.strip() and key not in answer,
                        "response mismatch")
                (trial.root / "answer.txt").write_text(answer, encoding="utf8")
                export = json.loads(answer, object_pairs_hook=ae._unique)
                trial.verify(export)
                ev._save(trial.root, "orders", export)
                report["cases"][name] = trial.verify(json.loads((trial.root / "orders.json").read_bytes()))
            except Exception as exc:
                report["error"] = guard.failure or (str(exc) if isinstance(exc, live.ProbeError) else type(exc).__name__)
                break
            finally:
                pool.submit(trial.close).result()
                ev._save(trial.root, "navigation", dict(requests=trial.requests, calls=guard.calls))
        else:
            report["ok"] = True
    ev._save(root, "report", report)
    return report


if __name__ == "__main__":
    if not sys.stdin.isatty():
        raise SystemExit("需要交互终端")
    logging.disable(logging.CRITICAL)
    folder = ev.ROOT / ".keygen/paged-orders" / uuid4().hex
    print(folder, flush=True)
    result = probe(getpass("Test key: "), folder)
    print(encode(result))
    sys.exit(int(not result["ok"]))
