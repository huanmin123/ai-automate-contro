"""Offline terminal loop against a read-only loopback page with a changing ID."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import uuid4

import httpx
from playwright.sync_api import Locator

import account_agent_eval as ae
import account_eval as ev
from account_plan_repair import _disable_tracing
from probe_terminal_recovery import check
from test_account_plan_replay import sample_plan
from ai_automate_contro.ai import plan_tools
from ai_automate_contro.ai.run_recovery import RunJournal


GOAL = dict(objective="复验合成账户筛选与金额差额", constraints=["只改调试副本，禁止写回原件"],
            acceptance=["核对可见明细、导出和差额"])


def read(path):
    return json.loads(path.read_bytes())


@contextmanager
def site():
    state = dict(identifier="account", rows=ev.BASE, delta=0, requests=[])

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/accounts":
                self.send_error(404)
                return
            identifier = state["identifier"]
            rows = state["rows"]
            state["requests"].append(identifier)
            cells = "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows)
            total = sum(v for k, v in rows) + state["delta"]
            body = f"""<!DOCTYPE html><html><body>
<label>Account <input id="{identifier}" name="account"></label>
<h2 id="summary">total=0</h2>
<table id="items"><thead><tr><th>id</th><th>amount</th></tr></thead><tbody></tbody></table>
<script>document.querySelector('input').oninput = function() {{
 if (this.value === 'active') {{
  document.querySelector('tbody').innerHTML = '{cells}';
  document.querySelector('h2').textContent = 'total={total}';
 }}
}}</script></body></html>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/accounts", state
        finally:
            server.shutdown()
            thread.join()


def candidate(url, page):
    check(page["final_url"] == url and page["status"] == 200 and not page["navigation_error"], page)
    field, = page["inputs"]
    table, = page["tables"]
    heading, = page["headings"]
    check(field["label"] == "Account" and table["headers"][:2] == ["id", "amount"], page)
    controls = dict(table=table["selector"], total=heading["selector"],
                    inputs={"Account": field["selector"], "Password": "", "Token": ""}, button="")
    plan = sample_plan(dict(url=url, inputs=dict(ev.INPUTS, account="active")), controls)
    # Keep only the observed filter, with no login or submission steps.
    del plan["steps"][3:6]
    plan["steps"][2]["description"] = "填写账户筛选条件"
    return plan


def verdict(export):
    amount = sum(ev._indexed(export["rows"]).values())
    check(amount == export["row_sum"], "wrong row sum")
    delta = int(export["total_text"].removeprefix("total=")) - amount
    return dict(delta=delta, verdict="product_defect" if delta else "passed")


def verify(rows, delta, observed, export, answer):
    total = sum(value for key, value in rows)
    check(observed == dict(value="active", cells=[[key, str(value)] for key, value in rows],
                           text=f"total={total + delta}"), observed)
    check(ev._indexed(export["rows"]) == dict(rows) and export["total_text"] == observed["text"]
          and type(export["row_sum"]) is int and export["row_sum"] == total, export)
    check(answer == dict(delta=delta, verdict="product_defect" if delta else "passed"), answer)


class Session:
    def __init__(self, root):
        self.root = root
        self.model = ae.OfflineModel()
        self.model.reply = self.reply
        self.trace = []
        self.pending = None

    def send(self, client, request, **kwargs):
        response = self.model.send(request, **kwargs)
        delta = json.loads(response.text.splitlines()[0].removeprefix("data: "))["choices"][0]["delta"]
        if delta.get("tool_calls"):
            self.last_call, = delta["tool_calls"]
        return response

    def reply(self, body):
        if self.previous:
            assistant, msg = body["messages"][-2:]
            call, = assistant["tool_calls"]
            check(assistant["role"] == "assistant" and call["function"]["name"] == self.previous
                  and msg["role"] == "tool" and msg["tool_call_id"] == call["id"] == self.last_call["id"], msg)
            result = json.loads(msg["content"])
            self.trace.append(dict(name=self.previous, result=result))
            ev._save(self.root, f"tool-{len(self.trace):02}", self.trace[-1])
            check(result.get("ok") is self.expected, str(result)[:800])
            self.results.append(result)
        if not self.actions:
            return json.dumps(self.final(self.results[-1]) if self.final else {"finished": True})
        name, args, self.expected = self.actions.pop(0)
        check(name in [item["function"]["name"] for item in body["tools"]], name)
        self.previous = name
        return name, args

    def ask(self, task, groups, actions, final=None):
        self.results, self.previous, self.final = [], None, final
        self.actions = list(actions)
        if groups is not None:
            self.actions.insert(0, ("select_tool_groups", dict(groups=groups), True))
        plan = dict(items=[dict(title="检查筛选和导出", status="in_progress")])
        if self.model.requests:
            plan["progress"] = dict(status="active")
        else:
            plan["goal"] = GOAL
        self.actions.insert(0, ("update_work_plan", plan, True))
        count = len(self.actions)
        response = self.agent.ask_once(task)
        check(not self.actions and len(self.results) == count, "incomplete turn")
        return self.results[-1], json.loads(response["assistant_message"])

    def prepare_debug(self, args):
        prepared, _ = self.ask("诊断本次失败，在调试副本准备修复。", ["debug"],
                               [("prepare_failure_debug_workspace", args, True)])
        return prepared

    def exercise(self, url, state, entered, pages):
        path = self.root / "plans/accounts/plan.json"
        args = dict(plan_path=str(path))
        task = f"在 {url} 将 Account 筛选为 active，提取账户 id 和 amount，导出明细与页面总额，核对差额。"
        inspection, _ = self.ask(task, ["browser"], [("inspect_web_page", dict(url=url, wait_ms=0), True)])
        plan = candidate(url, inspection["page"])
        self.ask(task, ["plan", "execution"], [
            ("create_plan_package", dict(package_path=str(path.parent), name="accounts", automation_type="browser"), True),
            ("write_plan_package_file", dict(args, relative_path="plan.json", json_value=plan), True),
            ("validate_plan", args, True)])
        original = path.read_bytes()
        check(read(path) == plan, "plan changed")
        state["identifier"] = "login-account"
        failed, _ = self.ask(task, ["execution"], [
            ("review_plan_quality", dict(args, user_request=task, evidence_summary=f"inspect_web_page {url}"), True),
            ("run_plan", args, False)])
        journal = RunJournal(self.root)
        pending, = journal.pending()
        run = Path(pending["output_dir"])
        failure = read(run / "result.json")
        check(failed["run_id"] == pending["run_id"] and pending["status"] == "unknown"
              and failure["status"] == "failed" and "Locator.fill: Timeout" in failure["error"]
              and read(Path(failure["failure_page_states"][0]))["fill_repair"]["old_selector"] == "#account"
              and entered == [path] and not pages, failed)
        self.pending = pending["run_id"]
        prepared = self.prepare_debug(args)
        root = Path(prepared["workspace"]["root"])
        workspace = dict(workspace=str(root))
        injected = root / "injected-plan/plan.json"
        fix = dict(workspace, user_hint="Account", apply=True)
        blocked, _ = self.ask("只修复 Account 的定位并尝试复验副本。", ["debug"], [
            ("propose_debug_fix", fix, True), ("run_debug_plan", workspace, False)])
        check(blocked.get("error_type") == "RunBlocked" and pending["run_id"] in blocked["error"]
              and entered == [path] and journal.pending() == [pending], blocked)
        fixed = injected.read_bytes()
        plan["steps"][2]["selector"] = "#login-account"
        check(read(injected) == plan and (root / "patch.diff").stat().st_size, "wrong patch")
        check(state["requests"] == ["account", "login-account"]
              and not list(path.parent.rglob("accounts.json")), "unexpected pre-recovery effects")
        journal.reconcile(pending["run_id"], "no_effect", "Synthetic GET-only fixture, timeout before fill, no export")
        check(not journal.pending() and entered == [path], "unexpected recovery execution")
        self.pending = None
        results = []
        for name, rows, delta in (("normal", ev.BASE, 0), ("defect", ev.ALTERNATE, 1)):
            state.update(rows=rows, delta=delta)
            result, answer = self.ask("已核实原运行未生效。运行修复副本并核对导出。", ["debug", "evidence"], [
                ("run_debug_plan", dict(workspace, run_name=name), True),
                ("read_output_artifact", dict(plan_path=str(injected), relative_path="json/accounts.json"), True)],
                final=lambda tool: verdict(json.loads(tool["content"])))
            execution = self.results[-2]
            record = journal.get(execution["run_id"])
            check(record["status"] == "completed" and Path(record["source"]) == path
                  and Path(record["entry"]) == injected and not journal.pending(), record)
            export = read(injected.parent / "output/json/accounts.json")
            check(not result["truncated"] and json.loads(result["content"]) == export, "artifact mismatch")
            verify(rows, delta, pages[-1], export, answer)
            ev._save(self.root, name, dict(record=record, page=pages[-1], export=export, answer=answer))
            results.append(answer)
            wrong = dict(export, rows=[dict(row) for row in export["rows"]])
            wrong["rows"][0]["id"] = "wrong"
            negatives = [(wrong, answer)]
            if delta:
                negatives.append((export, dict(delta=0, verdict="passed")))
            for bad, claim in negatives:
                try:
                    verify(rows, delta, pages[-1], bad, claim)
                except RuntimeError:
                    continue
                raise AssertionError("false positive")
        check(entered == [path, injected, injected] and len(pages) == 2 and injected.read_bytes() == fixed
              and original == path.read_bytes() == (root / "source-copy/plan.json").read_bytes(), "copy drift")
        ev._save(self.root, "report", dict(results=results, requests=state["requests"], patch=str(root / "patch.diff"),
                                          tools=[item["name"] for item in self.trace], interrupted=pending["run_id"]))


def run(session):
    root = session.root
    print(root, flush=True)
    (root / "plans").mkdir(parents=True)
    service = dict(base_url="http://offline.invalid/v1", api_key="offline", model="test-model",
                   response_format="plain", stream=True, max_retries=0, context_window_tokens=128000)
    ev._save(root / "plans", "config", dict(ai_services={"default": service}))
    (root / "plan.config").write_text('{"default_ai_config_dir":"plans"}', encoding="utf8")
    entered, pages = [], []
    execute = plan_tools.execute_plan
    fill = Locator.fill

    def observe(runtime):
        browser, = runtime.sessions.values()
        page = browser.require_page()
        check(page.url == url and page.locator("h2").is_visible(), "unexpected page")
        pages.append(dict(value=page.locator("input").input_value(), text=page.locator("h2").inner_text(),
                          cells=[row.locator("td:visible").all_inner_texts()
                                 for row in page.locator("tbody tr:visible").all()]))

    def instrument(*args, **kwargs):
        entered.append(kwargs["plan_path"])
        check(kwargs.get("browser_observation_handler") is None, "unexpected observer")
        kwargs["browser_observation_handler"] = observe
        return execute(*args, **kwargs)

    def short_fill(locator, value, **kwargs):
        kwargs.setdefault("timeout", 1200)
        return fill(locator, value, **kwargs)

    with site() as (url, state), _disable_tracing(), patch.object(Locator, "fill", short_fill), \
            patch.object(httpx.Client, "send", lambda client, request, **kw: session.send(client, request, **kw)), \
            patch.object(plan_tools, "execute_plan", instrument):
        session.agent = ae.terminal.AITerminal(root, thread_id="loop")
        try:
            session.exercise(url, state, entered, pages)
        finally:
            session.agent.close()
    print("verified", read(root / "report.json")["results"])


def main():
    run(Session(ev.ROOT / ".keygen/terminal-loop" / uuid4().hex))


if __name__ == "__main__":
    main()
