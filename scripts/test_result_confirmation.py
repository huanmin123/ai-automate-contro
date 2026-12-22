"""Lock residual-status behavior, the input-bound pattern, wait.different_from and wait.mode through cplan and local Chromium."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.app.cli import run_cplan_cli
from ai_automate_contro.engine.executor import execute_plan
from ai_automate_contro.plans.validator import validate_plan_file


# 提交后状态区只在首次提交时更新，后续提交保留上一次的提示（残留形态），本次结果只进日志区。
RESIDUAL_PAGE = """<!doctype html><html><body>
<input id="order"><button id="submit">提交</button>
<div id="status"></div><div id="log"></div>
<script>
document.getElementById('submit').onclick = () => {
  const value = document.getElementById('order').value;
  if (!document.getElementById('status').textContent) {
    document.getElementById('status').textContent = '已提交:' + value;
  }
  const entry = document.createElement('div');
  entry.className = 'entry';
  entry.textContent = 'entry:' + value;
  document.getElementById('log').appendChild(entry);
};
</script></body></html>"""

# 每次提交都把状态区更新为本次单号，页面不残留旧提示。
UPDATING_PAGE = """<!doctype html><html><body>
<input id="order"><button id="submit">提交</button>
<div id="status"></div><div id="log"></div>
<script>
document.getElementById('submit').onclick = () => {
  const value = document.getElementById('order').value;
  document.getElementById('status').textContent = '已提交:' + value;
  const entry = document.createElement('div');
  entry.className = 'entry';
  entry.textContent = 'entry:' + value;
  document.getElementById('log').appendChild(entry);
};
</script></body></html>"""


def fill(value):
    return dict(action="element", type="fill", browser="main", selector="#order", value=value)


def click():
    return dict(action="element", type="click", browser="main", selector="#submit")


def assert_text(expected, **options):
    return dict(dict(action="assert", type="text", browser="main", selector="#status", expected=expected), **options)


def wait(**options):
    return dict(dict(action="wait", browser="main"), **options)


def open_steps(uri):
    return [dict(action="open_browser", name="main", headed=False, use_profile=False),
            dict(action="navigate", type="goto", browser="main", url=uri)]


def extract_text(name, selector="#status"):
    return dict(action="extract", type="text", browser="main", selector=selector, output={"as": name})


def extract_count(name, selector):
    return dict(action="extract", type="count", browser="main", selector=selector, output={"as": name})


class ResultConfirmation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def page_uri(self, name):
        return (self.root / "plans" / name / "local.html").as_uri()

    def entry(self, name, page, steps, **variables):
        package = self.root / "plans" / name
        package.mkdir(parents=True, exist_ok=True)
        (package / "local.html").write_text(page, encoding="utf8")
        entry = package / "plan.json"
        entry.write_text(json.dumps(dict(name=name, automation_type="browser", steps=steps,
                                         variables=variables)), encoding="utf8")
        return entry

    def plan(self, name, page, steps, **variables):
        entry = self.entry(name, page, steps, **variables)
        self.assertTrue(validate_plan_file(entry, self.root).ok)
        return entry

    def issues(self, name, step):
        entry = self.entry(name, RESIDUAL_PAGE, open_steps(self.page_uri(name)) + [step], base="x")
        return [issue.format() for issue in validate_plan_file(entry, self.root).errors]

    def execute(self, entry, *, failed):
        output = entry.parent / "output"
        run = output / "run"
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            code = run_cplan_cli(self.root, ["run", "--file", str(entry), "--output-dir", str(run)])
        self.assertEqual(code == 0, not failed, stream.getvalue())
        result = json.loads((run / "result.json").read_bytes())
        self.assertEqual(result["status"], "failed" if failed else "passed", result)
        events = [json.loads(line) for line in (run / "events.jsonl").read_bytes().splitlines()]
        return result, events, run

    def residual_steps(self, page_uri):
        return open_steps(page_uri) + [fill("ORD-1"), click(), assert_text("已提交:ORD-1"), fill("ORD-2"), click()]

    def baseline_steps(self, name, extract):
        return open_steps(self.page_uri(name)) + [fill("ORD-1"), click(), extract]

    def failure_html(self, result):
        html, = result["failure_htmls"]
        return Path(html).read_text(encoding="utf8")

    def test_residual_prompt_passes_generic_assert(self):
        # 已知限制：残留提示让 contains 断言误通过，只有绑定本次输入的断言能拒绝它。
        name = "residual-false-pass"
        entry = self.plan(name, RESIDUAL_PAGE, self.residual_steps(self.page_uri(name))
                          + [assert_text("已提交", mode="contains"), assert_text("已提交:ORD-2")],
                          order_id="ORD-2")
        result, events, run = self.execute(entry, failed=True)
        messages = [event["message"] for event in events]
        self.assertIn("step 8 finished", messages, events)
        self.assertNotIn("step 9 finished", messages, messages)
        self.assertIn("已提交:ORD-2", result["error"])
        variables = self.read_failure_variables(run, "step-009-assert.json")
        self.assertEqual(variables["variables"]["order_id"], "ORD-2")

    def test_input_bound_wait_rejects_residual(self):
        name = "residual-bound-wait"
        entry = self.plan(name, RESIDUAL_PAGE, self.residual_steps(self.page_uri(name))
                          + [wait(type="text", selector="#status", text="已提交:ORD-2", mode="equals", timeout_ms=2000)],
                          order_id="ORD-2")
        result, events, run = self.execute(entry, failed=True)
        self.assertNotIn("step 8 finished", [event["message"] for event in events], events)
        variables = self.read_failure_variables(run, "step-008-wait.json")
        self.assertEqual(variables["variables"]["order_id"], "ORD-2")

    def test_input_bound_confirmation_passes_on_real_update(self):
        name = "bound-confirmation"
        entry = self.plan(name, UPDATING_PAGE,
                          open_steps(self.page_uri(name)) + [fill("{{order}}"), click(),
                           wait(type="text", selector="#status", text="{{order}}", mode="contains", timeout_ms=5000),
                           extract_text("status"), assert_text("{{order}}", mode="contains")],
                          order="ORD-9")
        result, events, run = self.execute(entry, failed=False)
        published = [event["fields"] for event in events if event["message"] == "output published"]
        self.assertEqual([item["name"] for item in published], ["status"], events)
        self.assertEqual(published[0]["action"], "extract")
        self.assertEqual(result["failure_variables"], [])

    def test_different_from_rejects_residual_value(self):
        name = "different-from-residual"
        entry = self.plan(name, RESIDUAL_PAGE, self.baseline_steps(name, extract_text("base"))
                          + [fill("ORD-2"), click(),
                             wait(type="text", selector="#status", text="已提交", mode="contains",
                                  different_from="{{base}}", timeout_ms=2000)])
        result, events, run = self.execute(entry, failed=True)
        messages = [event["message"] for event in events]
        self.assertIn("step 7 finished", messages, messages)
        self.assertNotIn("step 8 finished", messages, messages)
        self.assertIn("different_from", result["error"])
        self.assertIn("基线", result["error"])
        html = self.failure_html(result)
        self.assertIn("entry:ORD-2", html)
        self.assertIn("已提交:ORD-1", html)

    def test_different_from_still_requires_expected_text(self):
        name = "different-from-and"
        entry = self.plan(name, UPDATING_PAGE, self.baseline_steps(name, extract_text("base"))
                          + [fill("ORD-2"), click(),
                             wait(type="text", selector="#status", text="不存在的内容", mode="contains",
                                  different_from="{{base}}", timeout_ms=2000)])
        result, events, run = self.execute(entry, failed=True)
        self.assertIn("different_from", result["error"])
        self.assertIn("不匹配期望", result["error"])
        self.assertIn("已提交:ORD-2", self.failure_html(result))

    def test_different_from_text_equals_keeps_baseline(self):
        name = "different-from-text-equals"
        entry = self.plan(name, RESIDUAL_PAGE, self.baseline_steps(name, extract_text("base"))
                          + [fill("ORD-2"), click(),
                             wait(type="text", selector="#status", text="已提交:ORD-1", mode="equals",
                                  different_from="{{base}}", timeout_ms=2000)])
        result, events, run = self.execute(entry, failed=True)
        messages = [event["message"] for event in events]
        self.assertIn("step 7 finished", messages, messages)
        self.assertNotIn("step 8 finished", messages, messages)
        self.assertIn("different_from", result["error"])
        self.assertIn("仍等于基线", result["error"])

    def test_different_from_passes_after_change(self):
        name = "different-from-updated"
        entry = self.plan(name, UPDATING_PAGE, self.baseline_steps(name, extract_text("base"))
                          + [fill("ORD-2"), click(),
                             wait(type="text", selector="#status", text="已提交:ORD-2", mode="equals",
                                  different_from="{{base}}", timeout_ms=5000)])
        result, events, run = self.execute(entry, failed=False)
        self.assertEqual(result["failure_variables"], [])

    def test_different_from_count_requires_change(self):
        def package(name, tail):
            return self.plan(name, UPDATING_PAGE,
                             self.baseline_steps(name, extract_count("base", "#log .entry")) + tail)
        hold = wait(type="count", selector="#log .entry", expected=1, mode="gte",
                    different_from="{{base}}", timeout_ms=2000)
        result, events, run = self.execute(package("different-from-count", [hold]), failed=True)
        self.assertIn("different_from", result["error"])
        self.assertIn("基线", result["error"])
        self.execute(package("different-from-count-updated", [fill("ORD-2"), click(), hold]), failed=False)

    def test_different_from_rejects_unusable_baselines(self):
        cases = [
            ("list", wait(type="text", selector="#status", text="已提交", different_from="{{items}}"),
             dict(items=["a", "b"]), ("different_from", "list")),
            ("bool", wait(type="text", selector="#status", text="已提交", different_from="{{flag}}"),
             dict(flag=True), ("different_from", "bool")),
            ("none", wait(type="text", selector="#status", text="已提交", different_from="{{nothing}}"),
             dict(nothing=None), ("different_from", "NoneType")),
            ("count-bool", wait(type="count", selector="#log .entry", expected=1, different_from="{{flag}}"),
             dict(flag=True), ("different_from", "bool")),
            ("count-text", wait(type="count", selector="#log .entry", expected=1, different_from="abc"),
             {}, ("different_from", "abc")),
        ]
        for label, step, variables, fragments in cases:
            with self.subTest(label):
                name = "different-from-" + label
                entry = self.plan(name, UPDATING_PAGE, open_steps(self.page_uri(name)) + [step], **variables)
                result, events, run = self.execute(entry, failed=True)
                for fragment in fragments:
                    self.assertIn(fragment, result["error"])
        # 渲染为空的基线等于未提供：匹配时按原行为通过，不匹配时按原文案超时。
        for label, text, failed in (("different-from-empty", "已提交", False),
                                    ("different-from-empty-timeout", "不存在的内容", True)):
            entry = self.plan(label, UPDATING_PAGE, open_steps(self.page_uri(label)) + [fill("ORD-1"), click(),
                              wait(type="text", selector="#status", text=text, different_from="{{base}}",
                                   timeout_ms=2000 if failed else 5000)], base="")
            result, events, run = self.execute(entry, failed=failed)
            if failed:
                self.assertNotIn("different_from", result["error"])

    def test_different_from_strips_text_baseline(self):
        for name, mode, text in (("different-from-padded", "contains", "已提交"),
                                 ("different-from-padded-equals", "equals", "已提交:ORD-1")):
            with self.subTest(mode=mode):
                entry = self.plan(name, RESIDUAL_PAGE, open_steps(self.page_uri(name)) + [fill("ORD-1"), click(),
                                  wait(type="text", selector="#status", text=text, mode=mode,
                                       different_from="{{base}}", timeout_ms=2000)],
                                  base="  已提交:ORD-1  ")
                result, events, run = self.execute(entry, failed=True)
                self.assertIn("基线", result["error"])

    def test_different_from_count_still_requires_expected(self):
        name = "different-from-count-and"
        entry = self.plan(name, UPDATING_PAGE, self.baseline_steps(name, extract_count("base", "#log .entry"))
                          + [fill("ORD-2"), click(),
                             wait(type="count", selector="#log .entry", expected=3, mode="gte",
                                  different_from="{{base}}", timeout_ms=2000)])
        result, events, run = self.execute(entry, failed=True)
        self.assertIn("different_from", result["error"])
        self.assertIn("不匹配期望", result["error"])
        self.assertNotIn("仍等于基线", result["error"])

    def test_different_from_count_equals_and_lte_keep_baseline(self):
        def package(name, before, after, step):
            steps = open_steps(self.page_uri(name))
            for order in before:
                steps += [fill(order), click()]
            steps.append(extract_count("base", "#log .entry"))
            for order in after:
                steps += [fill(order), click()]
            return self.plan(name, UPDATING_PAGE, steps + [step])

        equals = wait(type="count", selector="#log .entry", expected=2, different_from="{{base}}", timeout_ms=2000)
        result, events, run = self.execute(package("different-from-count-equals", ["ORD-1", "ORD-2"], [], equals), failed=True)
        self.assertIn("基线", result["error"])
        lte = wait(type="count", selector="#log .entry", expected=5, mode="lte",
                   different_from="{{base}}", timeout_ms=2000)
        result, events, run = self.execute(package("different-from-count-lte", ["ORD-1"], [], lte), failed=True)
        self.assertIn("基线", result["error"])
        self.execute(package("different-from-count-lte-updated", ["ORD-1"], ["ORD-2"], lte), failed=False)

    def test_wait_mode_static_contract(self):
        text = dict(type="text", selector="#status", text="已提交")
        count = dict(type="count", selector="#log .entry", expected=1)
        rejected = [
            ("text-typo", wait(**text, mode="contians")),
            ("text-gte", wait(**text, mode="gte")),
            ("text-empty", wait(**text, mode="")),
            ("text-null", wait(**text, mode=None)),
            ("count-contains", wait(**count, mode="contains")),
            ("count-string-number", wait(**count, mode="3")),
            ("count-number", wait(**count, mode=3)),
        ]
        accepted = [
            ("text-contains", wait(**text, mode="contains")),
            ("text-equals", wait(**text, mode="equals")),
            ("text-default", wait(**text)),
            ("count-equals", wait(**count, mode="equals")),
            ("count-gte", wait(**count, mode="gte")),
            ("count-lte", wait(**count, mode="lte")),
            ("count-default", wait(**count)),
            ("text-template", wait(**text, mode="{{m}}")),
            ("count-template", wait(**count, mode="{{m}}")),
        ]
        for label, step in rejected:
            with self.subTest(label):
                errors = self.issues("mode-" + label, step)
                self.assertTrue(errors, errors)
                self.assertIn("mode 不支持的取值", "\n".join(errors))
        for label, step in accepted:
            with self.subTest(label):
                self.assertEqual(self.issues("mode-" + label, step), [])

    def test_wait_mode_rejected_before_running(self):
        step = wait(type="text", selector="#status", text="已提交", mode="contians", timeout_ms=200)
        # 命令行入口先预校验，失败时不进入执行。
        cli_entry = self.entry("mode-cli", UPDATING_PAGE, open_steps(self.page_uri("mode-cli")) + [fill("ORD-1"), click(), step])
        run = cli_entry.parent / "output" / "run"
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            code = run_cplan_cli(self.root, ["run", "--file", str(cli_entry), "--output-dir", str(run)])
        self.assertEqual(code, 1, stream.getvalue())
        self.assertIn("mode 不支持的取值：contians", stream.getvalue())
        self.assertFalse((run / "result.json").exists())
        # 不经命令行预校验的入口只靠执行器自己的校验。
        guard_entry = self.entry("mode-guard", UPDATING_PAGE,
                                 open_steps(self.page_uri("mode-guard")) + [fill("ORD-1"), click(), step])
        with self.assertRaises(ValueError) as caught:
            execute_plan(json.loads(guard_entry.read_text(encoding="utf8")), self.root,
                         plan_path=guard_entry, log_echo=False)
        self.assertIn("plan 校验失败，拒绝运行", str(caught.exception))
        self.assertIn("mode 不支持的取值：contians", str(caught.exception))
        self.assertFalse((guard_entry.parent / "output").exists())

    def test_different_from_static_contract(self):
        text = dict(type="text", selector="#status", text="已提交")
        count = dict(type="count", selector="#status", expected=1)
        rejected = [
            ("selector", wait(type="selector", selector="#status", different_from="x")),
            ("time", wait(type="time", different_from="x")),
            ("no-type", wait(different_from="x")),
            ("bool", wait(**text, different_from=True)),
            ("null", wait(**text, different_from=None)),
            ("list", wait(**text, different_from=[])),
            ("object", wait(**text, different_from={})),
            ("empty", wait(**text, different_from="")),
            ("count-default-mode", wait(**count, different_from=1)),
            ("count-equals", wait(**count, mode="equals", different_from=1)),
            ("count-mixed", wait(type="count", selector="#status", expected="3", different_from=3)),
            ("text-equals", wait(**text, mode="equals", different_from="已提交")),
            ("text-padded", wait(type="text", selector="#status", text=" 已提交 ", mode="equals", different_from="已提交")),
            ("text-numeric", wait(type="text", selector="#status", text=123, mode="equals", different_from="123")),
            ("count-float", wait(type="count", selector="#status", expected=3.0, different_from=3)),
        ]
        accepted = [
            ("template", wait(**text, different_from="{{base}}")),
            ("text-template-pair", wait(type="text", selector="#status", text="{{x}}", mode="equals", different_from="{{x}}")),
            ("string", wait(**text, different_from="abc")),
            ("number", wait(**text, different_from=1)),
            ("float", wait(**text, different_from=1.5)),
            ("count-gte", wait(**count, mode="gte", different_from=1)),
            ("count-lte", wait(**count, mode="lte", different_from=1)),
            ("count-mixed-gte", wait(type="count", selector="#status", expected="3", mode="gte", different_from=3)),
            ("text-default-mode", wait(**text, different_from="已提交")),
            ("text-contains", wait(**text, mode="contains", different_from="已提交")),
        ]
        for label, step in rejected:
            with self.subTest(label):
                errors = self.issues("static-" + label, step)
                self.assertTrue(errors, errors)
                self.assertIn("different_from", "\n".join(errors))
        self.assertIn("time", "\n".join(self.issues("static-no-type-again", wait(different_from="x"))))
        for label, step in accepted:
            with self.subTest(label):
                self.assertEqual(self.issues("static-" + label, step), [])

    def read_failure_variables(self, run, filename):
        self.assertEqual(len(json.loads((run / "result.json").read_bytes())["failure_variables"]), 1)
        path = run / "failure-variables" / filename
        self.assertTrue(path.is_file(), path)
        return json.loads(path.read_bytes())


if __name__ == "__main__":
    unittest.main()
