"""Offline Chromium warehouse booking with an independent submission ledger."""
from contextlib import closing
import json
from math import ceil
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import Browser, sync_playwright

from account_eval import ROOT, _save
from ai_automate_contro.engine.executor import execute_plan


PAGES = {
    "": """<button id="open" onclick="window.open('/book')">Book shipment</button>
           <output id="receipt"></output>""",
    "book": '<iframe id="editor" title="Booking" src="/form" width="700" height="400"></iframe>',
    "form": """<form hidden>
      <label>Shipment<input name="shipment" required></label>
      <label>Units<input name="units" type="number" min="1" required></label>
      <label>Zone<select name="zone"></select></label>
      <label><input name="mode" type="radio" value="pickup" checked>Pickup</label>
      <label><input name="mode" type="radio" value="delivery">Delivery</label>
      <label><input name="notify" type="checkbox" value="yes">Notify</label>
      <button>Reserve</button>
    </form><output id="saved"></output>
    <script>
    const form = document.querySelector('form');
    const saved = document.querySelector('#saved');
    let count = 0;
    fetch('/zones').then(r => r.json()).then(zones => {
        for (const zone of zones) form.elements.zone.add(new Option(zone, zone));
        form.hidden = false;
        console.log('zones ready');
    });
    form.onsubmit = async event => {
        event.preventDefault();
        if (!confirm("Reserve shipment?")) return;
        const body = JSON.stringify(Object.fromEntries(new FormData(form)));
        const response = await fetch('/reserve', {method: 'POST', body});
        const receipt = await response.text();
        saved.textContent = receipt;
        top.opener.document.querySelector('#receipt').textContent = receipt;
        saved.dataset.count = ++count;
    };
    </script>""",
}
CASES = ("explore", "normal", "wrong", "missing", "duplicate")


def require(condition, message):
    if not condition:
        raise ValueError(message)


class Booking:
    """Install on a fresh context with service workers blocked, before navigation."""

    def __init__(self):
        self.url = f"https://{uuid4().hex}.invalid/"
        self.inputs = dict(shipment="S-" + uuid4().hex[:10], units="13", zone="West", mode="delivery", notify="yes")
        self.events = []
        self.ledger = []
        self.dom = {}

    def install(self, context):
        context.route("**/*", self.route)
        context.on("console", lambda message: self.events.append(message.text))
        context.on("dialog", lambda dialog: self.events.append(f"{dialog.type} {dialog.message}"))

    def route(self, route):
        request = route.request
        path = request.url.removeprefix(self.url)
        self.events.append(f"{request.method} /{path}")
        if request.method == "GET" and path in PAGES:
            route.fulfill(content_type="text/html", body="<!doctype html>" + PAGES[path])
        elif request.method == "GET" and path == "zones":
            route.fulfill(json=["East", "West"])
        elif request.method == "POST" and path == "reserve":
            raw = request.post_data
            data = json.loads(raw)
            boxes = (int(data["units"]) + 3) // 4
            receipt = f"{data['shipment']} / {data['zone']} / {boxes} boxes / {uuid4().hex}"
            self.ledger.append(dict(body=raw, receipt=receipt))
            route.fulfill(content_type="text/plain", body=receipt)
        else:
            route.abort()

    def capture(self, main, popup, active):
        frame = popup.frame_locator("#editor")
        self.dom.update(
            main=main.url, popup=popup.url, active=active, opener=popup.opener() == main,
            frames=[f.url for f in popup.frames], pages=len(main.context.pages),
            fields={name: frame.locator(f"[name={name}]").input_value() for name in ("shipment", "units", "zone")},
            mode=frame.locator("[name=mode]:checked").input_value(),
            notify=frame.locator("[name=notify]").is_checked(),
            saved=frame.locator("#saved:visible").inner_text(),
            receipt=main.locator("#receipt:visible").inner_text(),
        )

    def observe(self, state):
        session = state.require_session("main")
        self.capture(session.require_page("main"), session.require_page("booking"), session.current_page_name)


def explore(booking):
    with sync_playwright() as p, closing(p.chromium.launch()) as browser:
        context = browser.new_context(service_workers="block")
        context.set_default_timeout(5000)
        booking.install(context)
        main = context.new_page()
        main.goto(booking.url)
        with main.expect_popup() as info:
            main.get_by_role("button", name="Book shipment").click()
        popup = info.value
        frame = popup.frame_locator('iframe[title="Booking"]')
        frame.get_by_label("Shipment").fill(booking.inputs["shipment"])
        frame.get_by_label("Units").fill(booking.inputs["units"])
        frame.get_by_label("Zone").select_option(booking.inputs["zone"])
        frame.get_by_label("Delivery").check()
        frame.get_by_label("Notify").check()
        popup.once("dialog", lambda dialog: dialog.accept())
        frame.get_by_role("button", name="Reserve").click()
        main.bring_to_front()
        main.get_by_role("status").wait_for()
        booking.capture(main, popup, "main")


def plan(booking, case):
    def step(action, kind, **kwargs):
        return dict(action=action, type=kind, browser="main", **kwargs)

    def form(kind, selector, **kwargs):
        return step("element", kind, frame_selector="#editor", selector=selector, **kwargs)

    inputs = booking.inputs
    steps = [
        dict(action="open_browser", name="main", timeout_ms=5000, service_workers="block"),
        step("navigate", "goto", url=booking.url),
        step("event", "popup", popup_page="booking", switch=True,
             trigger=step("element", "click", selector="#open")),
        step("wait", "selector", frame_selector="#editor", selector="form:not([hidden])"),
        form("fill", "[name=shipment]", value=inputs["shipment"]),
        form("fill", "[name=units]", value="8" if case == "wrong" else inputs["units"]),
        form("select", "[name=zone]", value=inputs["zone"]),
        form("check", "[value=delivery]"),
    ]
    if case != "missing":
        steps.append(form("check", "[name=notify]"))
    for number in ([1, 2] if case == "duplicate" else [1]):
        steps.extend([
            step("dialog", "accept", trigger=form("click", "button")),
            step("wait", "selector", frame_selector="#editor", selector=f'#saved[data-count="{number}"]'),
        ])
    steps.extend([
        step("page", "switch", page="main"),
        step("extract", "text", selector="#receipt", output={"as": "receipt"}),
        dict(action="write", type="json", path="receipt.json", value={"receipt": "{{receipt}}"}),
    ])
    return dict(name="booking", automation_type="browser", steps=steps)


def execute(folder, booking, case):
    entry = folder / "plan.json"
    _save(folder, "plan", plan(booking, case))
    original = Browser.new_context

    def new_context(browser, **kwargs):
        context = original(browser, **kwargs)
        booking.install(context)
        return context

    with patch.object(Browser, "new_context", new_context):
        result = execute_plan(json.loads(entry.read_bytes()), folder, plan_path=entry,
                              browser_observation_handler=booking.observe, log_echo=False)
    output = folder / "output"
    path, = output.glob("*/result.json")
    require(json.loads(path.read_bytes()) == result.to_dict() and result.status == "passed"
            and result.output_dir == str(path.parent) and result.plan_path == str(entry)
            and result.metadata["last_dialog_message"] == "Reserve shipment?", "run result mismatch")
    events = [json.loads(line) for line in (path.parent / "events.jsonl").read_bytes().splitlines()]
    switches = [(event["message"], event["fields"]["page"]) for event in events
                if event["message"] in ("popup captured", "page switched")]
    require(switches == [("popup captured", "booking"), ("page switched", "main")], "page switch mismatch")
    return json.loads((output / "json/receipt.json").read_bytes())


def check(booking, export, *, discovery=False):
    """Check the entire observation before classifying any business error."""
    url, dom, ledger = booking.url, booking.dom, booking.ledger
    require(dom["main"] == url and dom["popup"] == url + "book" and dom["opener"] and dom["pages"] == 2
            and dom["active"] == "main" and dom["frames"] == [url + "book", url + "form"], "page mismatch")
    expected = ["GET /", "GET /book", "GET /form", "GET /zones", "zones ready"]
    expected += ["confirm Reserve shipment?", "POST /reserve"] * len(ledger)
    require(ledger and booking.events == expected, f"unexpected events: {booking.events}")
    fields = dict(dom["fields"], mode=dom["mode"])
    if dom["notify"]:
        fields["notify"] = "yes"
    receipts = set()
    for record in ledger:
        require(json.loads(record["body"]) == fields, "POST differs from controls")
        shipment, zone, boxes, uid = record["receipt"].split(" / ")
        require((shipment, zone, boxes) == (fields["shipment"], fields["zone"],
                f"{ceil(int(fields['units']) / 4)} boxes") and len(uid) == 32 and uid not in receipts,
                "invalid booking result")
        receipts.add(uid)
    require(dom["receipt"] == dom["saved"] == ledger[-1]["receipt"], "receipt mismatch")
    if not discovery:
        require(export == {"receipt": dom["receipt"]}, "export mismatch")
    return dict(submissions=len(ledger), missing=sorted(booking.inputs.keys() - fields.keys()),
                wrong={k: v for k, v in fields.items() if booking.inputs.get(k) != v})


def run_case(folder, case):
    output = folder / "output"
    output.mkdir(parents=True)
    booking = Booking()
    _save(output, "task", dict(url=booking.url, inputs=booking.inputs))
    try:
        if case == "explore":
            explore(booking)
            export = None
        else:
            export = execute(folder, booking, case)
    finally:
        _save(output, "observed", dict(events=booking.events, ledger=booking.ledger, dom=booking.dom))
    score = check(booking, export, discovery=case == "explore")
    _save(output, "score", score)
    expected = dict(submissions=2 if case == "duplicate" else 1,
                    missing=["notify"] if case == "missing" else [],
                    wrong={"units": "8"} if case == "wrong" else {})
    require(score == expected, f"{case} unexpected score: {score}")
    return score


def probe(root):
    root.mkdir(parents=True)
    report = dict(ok=False, cases={})
    start = monotonic()
    try:
        for case in CASES:
            report["cases"][case] = run_case(root / case, case)
        report["ok"] = True
    except Exception as exc:
        report.update(failed=case, error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        report["elapsed_seconds"] = round(monotonic() - start, 3)
        _save(root, "report", report)
    return report


if __name__ == "__main__":
    root = ROOT / ".keygen/complex-browser" / uuid4().hex
    print(root, flush=True)
    print(json.dumps(probe(root), indent=2))
