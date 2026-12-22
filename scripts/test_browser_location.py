"""Lock replay-side locator behavior: strict multi-match, index selection, replaced nodes and hidden elements."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.app.cli import run_cplan_cli
from ai_automate_contro.plans.validator import validate_plan_file


# 两个同名按钮都没有唯一属性，同一个选择器会命中两个；点击后把名字写进 #log。
DUPLICATE_PAGE = """<!doctype html><html><body>
<button class="action" onclick="hit('first')">提交</button>
<button class="action" onclick="hit('second')">提交</button>
<div id="log"></div>
<script>
function hit(name) {
  const entry = document.createElement('span');
  entry.className = 'entry';
  entry.textContent = name;
  document.getElementById('log').appendChild(entry);
}
</script>
</body></html>"""

# 点击 #replace 用新节点替换 #target，新节点点击后记录 new，旧节点记录 old。
REPLACE_PAGE = """<!doctype html><html><body>
<button id="target">目标</button>
<button id="replace" onclick="
  const old = document.getElementById('target');
  const fresh = document.createElement('button');
  fresh.id = 'target';
  fresh.textContent = '目标';
  fresh.addEventListener('click', () => hit('new'));
  old.replaceWith(fresh);
">替换</button>
<div id="log"></div>
<script>
function hit(name) {
  const entry = document.createElement('span');
  entry.className = 'entry';
  entry.textContent = name;
  document.getElementById('log').appendChild(entry);
}
document.getElementById('target').addEventListener('click', () => hit('old'));
</script>
</body></html>"""

HIDDEN_PAGE = """<!doctype html><html><body>
<button id="ghost" style="display:none">隐藏</button>
</body></html>"""

# 点击 #inject 在 #box 头部插入一个隐藏按钮，位置上移后 button:nth-of-type(2) 从乙变成甲。
SHIFT_PAGE = """<!doctype html><html><body>
<button id="inject" onclick="
  const hidden = document.createElement('button');
  hidden.style.display = 'none';
  hidden.textContent = '隐藏';
  document.getElementById('box').prepend(hidden);
">注入</button>
<div id="box">
  <button onclick="hit('甲')">甲</button>
  <button onclick="hit('乙')">乙</button>
</div>
<div id="log"></div>
<script>
function hit(name) {
  const entry = document.createElement('span');
  entry.className = 'entry';
  entry.textContent = name;
  document.getElementById('log').appendChild(entry);
}
</script>
</body></html>"""


# 第一个 .dup 隐藏、第二个可见；if 条件的 selector_visible 不写 index 时只看第一个。
CONDITION_PAGE = """<!doctype html><html><body>
<div id="box">
  <button class="dup" style="display:none">隐藏</button>
  <button class="dup" onclick="mark()">可见</button>
</div>
<div id="log"></div>
<script>
function mark() {
  document.getElementById('log').textContent = 'else';
}
</script>
</body></html>"""


def open_steps(uri):
    return [dict(action="open_browser", name="main", headed=False, use_profile=False),
            dict(action="navigate", type="goto", browser="main", url=uri)]


def click(selector, **options):
    return dict(dict(action="element", type="click", browser="main", selector=selector), **options)


def assert_text(selector, expected, **options):
    return dict(dict(action="assert", type="text", browser="main", selector=selector, expected=expected), **options)


class BrowserLocation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def plan(self, name, page, tail):
        package = self.root / "plans" / name
        package.mkdir(parents=True, exist_ok=True)
        (package / "local.html").write_text(page, encoding="utf8")
        entry = package / "plan.json"
        steps = open_steps((package / "local.html").as_uri()) + tail
        entry.write_text(json.dumps(dict(name=name, automation_type="browser", steps=steps)), encoding="utf8")
        self.assertTrue(validate_plan_file(entry, self.root).ok)
        return entry

    def execute(self, entry, *, failed):
        output = entry.parent / "output"
        run = output / "run"
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            code = run_cplan_cli(self.root, ["run", "--file", str(entry), "--output-dir", str(run)])
        self.assertEqual(code == 0, not failed, stream.getvalue())
        result = json.loads((run / "result.json").read_bytes())
        self.assertEqual(result["status"], "failed" if failed else "passed", result)
        return result

    def failure_html(self, result):
        html, = result["failure_htmls"]
        return Path(html).read_text(encoding="utf8")

    def test_unbounded_multi_match_fails_strict(self):
        name = "location-strict"
        entry = self.plan(name, DUPLICATE_PAGE, [click(".action")])
        result = self.execute(entry, failed=True)
        self.assertIn("strict mode violation", result["error"])
        self.assertIn("resolved to 2 elements", result["error"])
        self.assertNotIn('class="entry"', self.failure_html(result))

    def test_index_selects_second_duplicate(self):
        name = "location-index"
        entry = self.plan(name, DUPLICATE_PAGE, [click(".action", index=1), assert_text("#log", "second")])
        result = self.execute(entry, failed=False)
        self.assertEqual(result["failure_variables"], [])

    def test_click_after_node_replacement_uses_new_node(self):
        # 现状：回放不校验节点身份，同一 locator 在节点替换后会操作新节点。
        name = "location-replaced-node"
        entry = self.plan(name, REPLACE_PAGE, [click("#target"), click("#replace"), click("#target"),
                                               assert_text("#log", "oldnew")])
        result = self.execute(entry, failed=False)
        self.assertEqual(result["failure_variables"], [])

    def test_hidden_single_target_times_out(self):
        name = "location-hidden"
        entry = self.plan(name, HIDDEN_PAGE, [click("#ghost", timeout=500)])
        result = self.execute(entry, failed=True)
        self.assertIn("Timeout", result["error"])
        self.assertIn("element is not visible", result["error"])

    def test_nth_of_type_shifts_with_hidden_sibling(self):
        # 现状：nth-of-type 计入隐藏兄弟节点，结构变化后同一选择器会选中另一个按钮。
        name = "location-nth-shift"
        entry = self.plan(name, SHIFT_PAGE, [click("#inject"), click("#box button:nth-of-type(2)"),
                                             assert_text("#log", "甲")])
        result = self.execute(entry, failed=False)
        self.assertEqual(result["failure_variables"], [])

    def test_condition_selector_visible_uses_first_match(self):
        # 现状：if 条件的 selector_visible 不写 index 时只检查第一个匹配元素，首个隐藏即为假。
        name = "location-condition-first"
        branch = {
            "action": "if",
            "condition": {"type": "selector_visible", "browser": "main", "selector": ".dup"},
            "else": [click(".dup", index=1)],
        }
        entry = self.plan(name, CONDITION_PAGE, [branch, assert_text("#log", "else")])
        result = self.execute(entry, failed=False)
        self.assertEqual(result["failure_variables"], [])

    def test_condition_selector_visible_with_index(self):
        # 现状：if 条件的 selector_visible 写 index 时检查指定下标的元素。
        name = "location-condition-index"
        branch = {
            "action": "if",
            "condition": {"type": "selector_visible", "browser": "main", "selector": ".dup", "index": 1},
            "then": [click(".dup", index=1)],
        }
        entry = self.plan(name, CONDITION_PAGE, [branch, assert_text("#log", "else")])
        result = self.execute(entry, failed=False)
        self.assertEqual(result["failure_variables"], [])


if __name__ == "__main__":
    unittest.main()
