"""Independent account-table benchmark. Only trusted Python adapters run in-process."""
from __future__ import annotations

import json
from pathlib import Path
import re
from uuid import uuid4

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "test-plans/http/browser-site-combo/resources/server.mjs"
INPUTS = {"account": "sample-user", "password": "sample-password", "token": "sample-token"}
CASES = ("baseline", "seed", "locators", "defect")
BASE = (("A-100", 13), ("B-200", 17), ("C-300", 12))
ALTERNATE = (("Z-08", 0), ("F-53", 24), ("T-19", 7), ("M-71", 21))


def _indexed(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("缺少账户行")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "amount"}:
            raise ValueError("账户列不符")
        key, amount = row["id"], row["amount"]
        if not isinstance(key, str) or not key.strip() or key in result:
            raise ValueError("账户 ID 为空或重复")
        if type(amount) is not int or amount < 0:
            raise ValueError("金额必须为非负整数")
        result[key] = amount
    return result


def score(seed, evidence, export, expected_delta=0):
    delta = None
    try:
        expected = _indexed(seed)
        if not isinstance(evidence, dict) or evidence.get("posts") != [INPUTS] or evidence.get("visible") is not True:
            raise ValueError("登录证据不符")
        if _indexed(evidence.get("rows")) != expected:
            raise ValueError("页面账户与种子不符")
        total = evidence.get("total")
        if type(total) is not int or total < 0:
            raise ValueError("页面总额无效")
        delta = total - sum(expected.values())
        if delta != expected_delta:
            raise ValueError("页面与预设场景不符")
        if not isinstance(export, dict) or _indexed(export.get("rows")) != expected:
            raise ValueError("导出账户与种子不符")
        if type(export.get("delta")) is not int or export["delta"] != delta:
            raise ValueError("差额不符")
        if export.get("verdict") != ("product_defect" if delta else "passed"):
            raise ValueError("业务结论不符")
    except ValueError as exc:
        return dict(ok=False, business_passed=False, delta=delta, error=str(exc))
    return dict(ok=True, business_passed=delta == 0, delta=delta, error="")


def _page(case):
    source = FIXTURE.read_text(encoding="utf8")
    templates = re.findall(r"function htmlPage\(\) \{\s*return `([^`]+)`;", source)
    if len(templates) != 1:
        raise ValueError("原页面模板已变化")
    html = templates[0].replace(r'\"', '"')
    if case == "locators":
        for key in ("account", "password", "token", "accounts", "total-result", "login-btn"):
            anchor = f'id="{key}"'
            if html.count(anchor) != 1:
                raise ValueError(f"定位目标已变化 {key}")
            html = html.replace(anchor, f'id="new-{key}"')
            html = re.sub(rf"#{key}(?=[\s\"])", f"#new-{key}", html)
    if case == "defect":
        anchor = 'totalResult.textContent = "total=" + total;'
        if html.count(anchor) != 1:
            raise ValueError("合计展示位置已变化")
        html = html.replace(anchor, 'totalResult.textContent = "total=" + (total + 1);')
    return html


class PageTools:
    def __init__(self, page):
        self._page = page

    def fill(self, label, value):
        self._page.get_by_label(label, exact=True).fill(value)

    def submit(self):
        self._page.get_by_role("button").click()
        self._page.get_by_role("table").wait_for()

    def read(self):
        page = self._page
        return {
            "labels": [label.strip() for label in page.locator("label:visible").all_inner_texts()],
            "buttons": page.get_by_role("button").all_inner_texts(),
            "table": [row.get_by_role("cell").all_inner_texts() for row in page.get_by_role("row").all()],
            "headers": page.get_by_role("columnheader").all_inner_texts(),
            "total_text": page.get_by_text(re.compile(r"^total=")).all_inner_texts(),
        }


def reference(task, tools):
    for label in tools.read()["labels"]:
        tools.fill(label, task["inputs"][label.lower()])
    tools.submit()
    data = tools.read()
    columns = data["headers"]
    rows = [{"id": cells[columns.index("id")], "amount": int(cells[columns.index("amount")])}
            for cells in data["table"] if cells]
    delta = int(data["total_text"][0].removeprefix("total=")) - sum(row["amount"] for row in rows)
    return dict(rows=rows, verdict="product_defect" if delta else "passed", delta=delta)


def _observe(page, posts):
    evidence = dict(posts=posts, visible=False, rows=[], total=None)
    if not page.locator('[data-state="logged-in"]').is_visible() or not page.locator("table").is_visible():
        return evidence
    evidence["visible"] = True
    for row in page.locator("tbody tr:visible").all():
        cells = row.locator("td:visible").all_inner_texts()
        if len(cells) != 4 or not re.fullmatch("[0-9]+", cells[3]):
            raise ValueError("页面列格式错误")
        evidence["rows"].append({"id": cells[0], "amount": int(cells[3])})
    total = page.locator("section > div:visible").inner_text()
    match = re.fullmatch("total=([0-9]+)", total)
    if match:
        evidence["total"] = int(match[1])
    return evidence


def _save(folder, name, data):
    with (folder / (name + ".json")).open("x", encoding="utf8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)


def install_fixture(context, case, url, posts, *, rejected=None):
    seed = [dict(id=key, amount=value) for key, value in (ALTERNATE if case == "seed" else BASE)]
    accounts = [dict(id=row["id"], name=f"User {i}", role="operator", amount=str(row["amount"]))
                for i, row in enumerate(seed)]
    html = _page(case)

    def route_request(route):
        request = route.request
        if request.url == url and request.method == "GET":
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif request.url == url + "api/login" and request.method == "POST":
            if rejected is not None and posts:
                rejected.append("duplicate login")
                route.abort()
                return
            payload = request.post_data_json
            posts.append(payload)
            route.fulfill(json={**payload, "ok": True, "accounts": accounts,
                                "session_id": f"session-{payload['account']}-{payload['token']}"})
        else:
            if rejected is not None:
                rejected.append(f"{request.method} {request.url}")
            route.abort()

    context.route("**/*", route_request)
    return seed


def run_case(browser, case, folder, candidate=reference):
    if case not in CASES:
        raise ValueError(case)
    folder.mkdir(parents=True, exist_ok=False)
    url = f"https://{uuid4().hex}.invalid/"
    task = dict(url=url, inputs=INPUTS.copy(), request="登录并导出账户 ID 和金额，逐行求和与页面总额一致才通过，报告页面总额减行和的差额。")
    _save(folder, "task", task)
    posts = []
    context = browser.new_context(service_workers="block")
    try:
        context.set_default_timeout(4000)
        seed = install_fixture(context, case, url, posts)
        _save(folder, "seed", seed)
        page = context.new_page()
        page.goto(url)
        try:
            export = candidate(task, PageTools(page))
        finally:
            _save(folder, "posts", posts)
            evidence = _observe(page, posts)
            _save(folder, "evidence", evidence)
        _save(folder, "export", export)
        report = score(seed, evidence, json.loads((folder / "export.json").read_text(encoding="utf8")),
                       expected_delta=int(case == "defect"))
    except Exception as exc:
        report = dict(ok=False, business_passed=False, delta=None, error=f"{type(exc).__name__}: {exc}")
    finally:
        context.close()
    _save(folder, "score", report)
    return report


def main():
    root = ROOT / ".keygen/account-eval" / uuid4().hex
    root.mkdir(parents=True, exist_ok=False)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            results = {case: run_case(browser, case, root / case) for case in CASES}
        finally:
            browser.close()
    print(json.dumps({"directory": str(root), "results": results}, ensure_ascii=False, indent=2))
    return int(not all(item["ok"] for item in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
