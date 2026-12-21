"""Exercise download checks and challenge detection through cplan and local Chromium."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.app.cli import run_cplan_cli
from ai_automate_contro.plans.validator import validate_plan_file


PAGE = """<!doctype html><body data-clicks="0">
<div class="login" hidden>hidden</div><div class="login">Sign in 403</div>
<a download="sample.bin" href="data:application/octet-stream;base64,YWJj">abc</a>
<a download="empty.bin" href="data:application/octet-stream;base64,">empty</a>
<script>document.onclick = () => ++document.body.dataset.clicks;</script>"""


def download(selector="a:first-of-type", **options):
    return dict(action="event", type="download", browser="main", path="sample.bin",
                trigger=dict(action="element", type="click", browser="main", selector=selector),
                output={"as": "receipt", "type": "string"}, **options)


def challenge(**options):
    return dict(dict(action="detect_challenge", browser="main", rules=[{"selector": ".login"}],
                     output={"as": "receipt"}), **options)


class BrowserGuards(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def plan(self, name, action, **variables):
        package = self.root / "plans" / name
        package.mkdir(parents=True, exist_ok=True)
        page = package / "local.html"
        page.write_text(PAGE, encoding="utf8")
        steps = [dict(action="open_browser", name="main", headed=False, use_profile=False),
                 dict(action="navigate", type="goto", browser="main", url=page.as_uri()),
                 action, dict(action="write", type="json", path="sentinel.json", value="{{receipt}}")]
        entry = package / "plan.json"
        entry.write_text(json.dumps(dict(name=name, automation_type="browser", steps=steps,
                                         variables=variables)), encoding="utf8")
        return entry

    def execute(self, entry, *, failed=False):
        output = entry.parent / "output"
        run = output / "run"
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            code = run_cplan_cli(self.root, ["run", "--file", str(entry), "--output-dir", str(run)])
        self.assertEqual(code == 0, not failed, stream.getvalue())
        self.assertTrue((run / "result.json").is_file(), stream.getvalue())
        result = json.loads((run / "result.json").read_bytes())
        self.assertEqual(result["status"], "failed" if failed else "passed", result)
        events = [json.loads(line) for line in (run / "events.jsonl").read_bytes().splitlines()]
        sentinel = output / "json/sentinel.json"
        self.assertEqual(sentinel.exists(), not failed)
        return result, events, None if failed else json.loads(sentinel.read_bytes())

    def test_static_contract(self):
        for step in (download(), challenge()):
            valid = validate_plan_file(self.plan("validate", step), self.root)
            self.assertTrue(valid.ok, valid.errors)
        for step in (download(min_bytes=True), download(min_bytes=-1), download(min_bytes=1.5),
                     download(expected_sha256="f" * 63), download(expected_sha256="z" * 64),
                     challenge(on_match="ignore"), challenge(rules=[]), challenge(rules=[{}]),
                     challenge(rules=[{"type": "unknown"}])):
            with self.subTest(step=step):
                self.assertFalse(validate_plan_file(self.plan("validate", step), self.root).ok)

    def test_download_boundary_and_empty_opt_in(self):
        for name, step, data in (
            ("boundary", download(min_bytes="{{size}}", expected_sha256="{{digest}}"), b"abc"),
            ("empty", download("a:last-of-type", min_bytes=0), b""),
        ):
            with self.subTest(name=name):
                digest = sha256(data).hexdigest()
                entry = self.plan(name, step, size=len(data), digest=digest.upper())
                target = entry.parent / "output/downloads/sample.bin"
                target.parent.mkdir(parents=True)
                target.write_bytes(b"old")
                result, events, receipt = self.execute(entry)
                self.assertEqual(receipt, str(target))
                self.assertEqual(result["metadata"]["downloads"], [receipt])
                self.assertEqual(list(target.parent.iterdir()), [target])
                self.assertEqual(target.read_bytes(), data)
                saved, = [event["fields"] for event in events if event["message"] == "download saved"]
                self.assertEqual((saved["bytes"], saved["sha256"]), (len(data), digest))

    def test_download_rejection_keeps_previous_file(self):
        for name, step, clicks in (
            ("empty", download("a:last-of-type"), 1),
            ("short", download(min_bytes=4), 1),
            ("wrong", download(expected_sha256="0" * 64), 1),
            ("bad_size", download(min_bytes="{{invalid}}"), 0),
            ("bad_digest", download(expected_sha256="{{invalid}}"), 0),
        ):
            with self.subTest(name=name):
                entry = self.plan(name, step, invalid=True)
                target = entry.parent / "output/downloads/sample.bin"
                target.parent.mkdir(parents=True)
                target.write_bytes(b"old")
                result, events, _ = self.execute(entry, failed=True)
                if clicks:
                    self.assertIn("min_bytes" if name != "wrong" else "expected_sha256", result["error"])
                self.assertEqual(list(target.parent.iterdir()), [target])
                self.assertEqual(target.read_bytes(), b"old")
                self.assertEqual(result["metadata"]["downloads"], [])
                self.assertFalse(any(e["message"] == "output published" and e["fields"]["name"] == "receipt"
                                     for e in events))
                html, = result["failure_htmls"]
                self.assertIn(f'data-clicks="{clicks}"', Path(html).read_text(encoding="utf8"))

    def test_challenge_default_report_and_index(self):
        for name, rule, matched in (
            ("any", {"selector": ".login"}, True),
            ("hidden", {"selector": ".login", "index": 0}, False),
            ("visible", {"selector": ".login", "index": 1}, True),
            ("missing", {"selector": ".absent"}, False),
        ):
            with self.subTest(name=name):
                step = challenge(rules=[rule]) if matched else challenge(rules=[rule], on_match="fail")
                _, _, receipt = self.execute(self.plan(name, step))
                match = dict(type="selector_visible", label="selector_visible", selector=".login",
                             text=None, value=None)
                self.assertEqual(receipt, dict(matched=matched, labels=["selector_visible"] if matched else [],
                                               matches=[match] if matched else []))

    def test_challenge_numeric_values_and_string_index(self):
        step = challenge(rules=[
            {"type": "text_contains", "text": "{{code}}"},
            {"type": "url_contains", "value": 403},
            {"selector": ".login", "index": "1"},
        ])
        entry = self.plan("error403", step, code=403)
        self.assertTrue(validate_plan_file(entry, self.root).ok)
        _, _, receipt = self.execute(entry)
        self.assertEqual(receipt["labels"], ["text_contains", "url_contains", "selector_visible"])
        self.assertEqual(receipt["matches"][0]["text"], 403)

    def test_challenge_publishes_before_stopping(self):
        entry = self.plan("stop", challenge(on_match="fail"))
        result, events, _ = self.execute(entry, failed=True)
        self.assertIn("detect_challenge", result["error"])
        self.assertTrue(result["failure_htmls"])
        published, = [i for i, e in enumerate(events)
                      if e["message"] == "output published" and e["fields"]["name"] == "receipt"]
        detected, = [i for i, e in enumerate(events) if e["message"] == "challenge detected"]
        self.assertLess(published, detected)
        self.assertEqual(events[detected]["fields"]["labels"], ["selector_visible"])


if __name__ == "__main__":
    unittest.main()
