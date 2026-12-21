"""Local Chromium checks for extract.paged_table and its plan contract."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.engine.executor import execute_plan
from ai_automate_contro.plans.validator import validate_plan_file


EXTRACT = dict(action="extract", type="paged_table", browser="main", headers=["id", "name"],
               next_selector=".next", expected_rows=5, output={"as": "records"})

PAGE = """<!doctype html><meta charset="utf-8">
<body data-clicks="0">
<table><thead><tr><th>id</th><th>name</th></tr></thead><tbody></tbody></table>
<button class="next">Next</button>
<script>
const scenario = SCENARIO;
const table = document.querySelector('table'), body = table.tBodies[0];
const next = document.querySelector('.next');
function show(ids) {
    body.innerHTML = ids.map(id => '<tr><td>' + id + '</td><td> A </td></tr>').join('');
}
show([1, 2]);
if (scenario === 'tables') document.body.append(table.cloneNode(true));
if (scenario === 'buttons') document.body.append(next.cloneNode(true));
if (scenario === 'short') next.disabled = true;
next.onclick = () => {
    const clicks = ++document.body.dataset.clicks;
    if (scenario === 'stuck') return;
    if (scenario === 'drift') table.tHead.rows[0].cells[0].textContent = 'code';
    if (scenario === 'loop') return show(clicks % 2 ? [2, 3] : [1, 2]);
    next.disabled = true;
    show([]);
    setTimeout(() => {
        if (clicks === 1) {
            show([2, 3]);
            setTimeout(() => next.disabled = false, 350);
        } else {
            show([4]);
        }
    }, 150);
};
</script>"""


class PagedTable(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def plan(self, scenario, extract):
        package = self.root / "plans" / scenario
        package.mkdir(parents=True, exist_ok=True)
        page = package / "table.html"
        page.write_text(PAGE.replace("SCENARIO", json.dumps(scenario)), encoding="utf8")
        steps = [dict(action="open_browser", name="main", headed=False, use_profile=False),
                 dict(action="navigate", type="goto", browser="main", url=page.as_uri()),
                 extract, dict(action="write", type="json", path="rows.json", value="{{records}}")]
        document = dict(name=scenario, automation_type="browser", steps=steps)
        entry = package / "plan.json"
        entry.write_text(json.dumps(document), encoding="utf8")
        return entry, document

    def test_static_contract(self):
        def validate(step):
            entry, _ = self.plan("validate", step)
            return validate_plan_file(entry, self.root)

        valid = validate(EXTRACT)
        self.assertTrue(valid.ok, valid.errors)
        for field in ("headers", "next_selector", "expected_rows", "output", "browser"):
            with self.subTest(missing=field):
                self.assertFalse(validate({k: v for k, v in EXTRACT.items() if k != field}).ok)
        for override in (dict(headers=[]), dict(headers=["id", "id"]), dict(headers=[" "]),
                         dict(headers=[1]), dict(next_selector=" "), dict(expected_rows=True),
                         dict(expected_rows=0), dict(timeout_ms=False), dict(max_pages=1.5),
                         dict(output={}), dict(selector="table"), dict(frame_selector="iframe")):
            with self.subTest(override=override):
                self.assertFalse(validate(dict(EXTRACT, **override)).ok)

    def test_recovers_and_exports_in_order(self):
        entry, document = self.plan("recover", EXTRACT)
        clicks = []

        def observe(state):
            page = next(iter(state.sessions["main"].pages.values()))
            clicks.append(page.locator("body").get_attribute("data-clicks"))

        result = execute_plan(document, self.root, entry, log_echo=False, browser_observation_handler=observe)
        self.assertEqual(result.status, "passed")
        self.assertEqual(clicks, ["2"])
        exported = entry.parent / "output/json/rows.json"
        self.assertEqual(json.loads(exported.read_bytes()), [dict(id=i, name="A") for i in "12234"])
        events = (Path(result.output_dir) / "events.jsonl").read_text(encoding="utf8").splitlines()
        accepted = [e["fields"] for e in map(json.loads, events) if e["message"] == "paged table accepted"]
        self.assertEqual([(e["page"], e["rows"], e["total"]) for e in accepted],
                         [(1, 2, 2), (2, 2, 4), (3, 1, 5)])

    def test_stops_without_partial_export(self):
        for scenario, clicks, options in (
            ("tables", 0, {}), ("buttons", 0, {}), ("drift", 1, {}), ("stuck", 1, {}),
            ("loop", 2, dict(expected_rows=7)), ("limit", 0, dict(max_pages=1)),
            ("short", 0, {}), ("overflow", 0, dict(expected_rows=1)),
            ("still_enabled", 0, dict(expected_rows=2)),
        ):
            with self.subTest(scenario=scenario):
                entry, document = self.plan(scenario, dict(EXTRACT, timeout_ms=1200, **options))
                run = entry.parent / "output/run"
                with self.assertRaises((ValueError, TimeoutError)):
                    execute_plan(document, self.root, entry, output_dir=run, log_echo=False)
                result = json.loads((run / "result.json").read_bytes())
                self.assertEqual(result["status"], "failed")
                html, = result["failure_htmls"]
                self.assertIn(f'data-clicks="{clicks}"', Path(html).read_text(encoding="utf8"))
                snapshot, = result["failure_page_states"]
                self.assertEqual(json.loads(Path(snapshot).read_bytes())["action"], "extract")
                self.assertFalse(list(entry.parent.rglob("rows.json")))
                events = (run / "events.jsonl").read_text(encoding="utf8").splitlines()
                self.assertFalse(any(e["message"] == "value extracted" for e in map(json.loads, events)))


if __name__ == "__main__":
    unittest.main()
