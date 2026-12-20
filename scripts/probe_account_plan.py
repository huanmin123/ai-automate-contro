"""Generate one native browser plan from an observed synthetic account task."""
from contextlib import closing
from getpass import getpass
import json
import logging
import os
import re
import sys
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import sync_playwright

import account_agent_eval as ae
import account_eval as ev
from account_plan_repair import CandidateIssues, repair_candidate
from account_plan_replay import replay_approved
import probe_account_agent as live


PROMPT = ae.PROMPT + """
同时生成可换数据复跑的原生 browser 计划。最终 JSON 恰好四键 rows、verdict、delta、plan。
必须先实际读取页面再登录，按登录前后的可见 controls 使用 CSS 定位。每轮最多调用一个工具。
不要使用 Markdown。plan 是对象，仅 name（英文标识符）、automation_type（browser）、steps（至多20步）。
steps 是扁平对象数组。action 是字符串。open_browser 例外，只写 action、name、description 三个字段，绝对不要添加 type 或 browser。其他动作的 type 是与 action 同级的独立字符串。每步要写无模板的中文 description。检查每个对象的括号闭合再提交。
action 写组件名，type 写该组件的操作。导航用 navigate 和 goto，填写用 element 和 fill，点击用 element 和 click，顺序不可互换。
本任务没有预定义输入变量。填写时将 inputs 中对应的原始字符串直接放进 value，不能把输入名写成模板。
以下是无顺序的字段字典，示例变量、控件、列名和网址必须按实际任务替换。只使用列出的字段，禁止任何附加参数。
{"action":"table","type":"group","source":"{{items}}","by":"tag","aggregations":{"s":{"sum":"price"}},"output":{"as":"sumValue","from":"0.s"},"description":"按标签汇总价格并取第一组标量"}
{"action":"element","type":"click","browser":"web","selector":"#send","description":"提交表单"}
{"action":"extract","type":"text","browser":"web","selector":"#status","output":{"as":"statusText"},"description":"读取状态原文"}
{"action":"table","type":"type_convert","source":"{{sourceRows}}","columns":{"price":"integer"},"output":{"as":"typed"},"description":"将价格转换为整数"}
{"action":"open_browser","name":"web","description":"打开浏览器"}
{"action":"table","type":"select","source":"{{data}}","columns":["code","price"],"output":{"as":"selected"},"description":"保留两列"}
{"action":"wait","type":"selector","browser":"web","selector":"#result","description":"等待结果可见"}
{"action":"table","type":"add_column","source":"{{typedRows}}","columns":{"tag":"all"},"output":{"as":"tagged"},"description":"增加值为all的固定列以便全表分组"}
{"action":"navigate","type":"goto","browser":"web","url":"任务原网址","description":"访问指定页面"}
{"action":"extract","type":"table","browser":"web","row_selector":"#grid tbody tr","cell_selector":"td","header_selector":"#grid thead th","include_header":true,"output":{"as":"records"},"description":"按页面表头抽取表格"}
{"action":"element","type":"fill","browser":"web","selector":"#field","value":"输入原值","description":"填写表单"}
{"action":"write","type":"json","path":"accounts.json","value":{"rows":"{{resultRows}}","row_sum":"{{sumNumber}}","total_text":"{{rawText}}"},"description":"导出核对数据"}
约束：只开一个会话，只访问用户网址，按 controls 的 #id 定位，三项输入分别填原值，点击一次。登录前若等待只能等待输入框或按钮。点击后必须等待表格或总额可见再抽取。
output.as 是唯一英文变量名。source 和写出字段均为前面已发布的完整变量引用。group 的 from 只能写在 output 内。最后只写一次 accounts.json，rows 仅含 id 和整数 amount，不带分组列；row_sum 为所有行的整数和；total_text 为页面总额的完整原文。计划中不能写死账户数据或计算结果。
"""


class PlanTransport(live.AccountTransport):
    prompt = PROMPT
    page_fields = live.AccountTransport.page_fields | {"controls"}

    def check_reply(self, request, data):
        names = live.check_stream(data, self.key)
        if len(names) > 1:
            raise live.ProbeError("parallel exploration is not allowed")
        if names == ["submit_login"]:
            history = json.loads(request.content)["messages"]
            if not any(m["role"] == "tool" and json.loads(m["content"])["controls"]["inputs"]
                       for m in history):
                raise live.ProbeError("missing pre-login observation")


class ObservedPage(ev.PageTools):
    def __init__(self, page, folder):
        super().__init__(page)
        self.folder = folder
        self.snapshots = []

    def read(self):
        result = super().read()
        page = self._page

        def identifier(locator):
            value = locator.get_attribute("id")
            if not value or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", value):
                raise ValueError("缺少可见控件 ID")
            return "#" + value

        result["controls"] = dict(
            inputs={label: identifier(page.get_by_label(label, exact=True)) for label in result["labels"]},
            button=identifier(page.get_by_role("button")),
            table=identifier(page.get_by_role("table")) if result["headers"] else None,
            total=identifier(page.get_by_text(re.compile(r"^total="))) if result["total_text"] else None,
        )
        self.snapshots.append(result)
        ev._save(self.folder, f"page-{len(self.snapshots)}", result)
        return result


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", value)


def approve(plan, task, controls):
    """Experiment-only allowlist. Production validation still runs separately."""
    require(isinstance(plan, dict) and set(plan) == {"name", "automation_type", "steps"}
            and identifier(plan["name"]) and plan["automation_type"] == "browser", "计划头不合规")
    require(re.fullmatch(r"https://[a-f0-9]{32}\.invalid/", task["url"]) and task["inputs"] == ev.INPUTS,
            "非合成任务")
    steps = plan["steps"]
    require(isinstance(steps, list) and 1 <= len(steps) <= 20, "步骤数不合规")
    reserved = {"last", "config", "project_root", "plan_dir", "resources_dir", "output_dir", "run_output_dir",
                "plan_dir_file_url", "resources_file_url", "output_dir_file_url", "run_output_dir_file_url"}
    issues = []
    published = {}
    fills = {selector: ev.INPUTS[label.lower()] for label, selector in controls["inputs"].items()}
    require(len(fills) == 3, "缺少输入控件")
    clicked = ready = False
    browser = None
    for i, step in enumerate(steps):
        error = f"第 {i+1} 步超出允许的操作或参数"
        require(isinstance(step, dict), error)
        fields = step.copy()
        description = fields.pop("description", None)
        require(isinstance(description, str) and 0 < len(description) <= 160
                and re.search("[一-鿿]", description) and not re.search(r"[{}\r\n]", description), error)
        action = fields.pop("action", None)
        if i == 0:
            if fields.get("type") == "browser":
                issues.append(dict(index=i+1, step=step, reason="open_browser 多写了 type 字段"))
                fields.pop("type")
            browser = fields.get("name")
            require(action == "open_browser" and set(fields) == {"name"} and identifier(browser), error)
            continue
        kind = fields.pop("type", None)
        if action in ("navigate", "element", "wait", "extract"):
            require(fields.pop("browser", None) == browser, error)
        if i == 1:
            require((action, kind) == ("navigate", "goto") and fields == {"url": task["url"]}, error)
        elif action == "element" and not clicked:
            selector = fields.get("selector")
            if kind == "fill":
                require(isinstance(selector, str) and selector in fills and set(fields) == {"selector", "value"}, error)
                label = next(k for k, v in controls["inputs"].items() if v == selector)
                if fields["value"] == "{{" + label.lower() + "}}":
                    issues.append(dict(index=i+1, step=step, reason="value 引用了未定义的输入变量"))
                else:
                    require(fields["value"] == fills[selector], error)
                del fills[selector]
            else:
                require(kind == "click" and not fills and fields == {"selector": controls["button"]}, error)
                clicked = True
        elif action == "wait" and kind == "selector":
            allowed = ((controls["table"], controls["total"]) if clicked
                       else (*controls["inputs"].values(), controls["button"]))
            require(set(fields) == {"selector"} and fields["selector"] in allowed, error)
            ready = clicked
        elif action in ("extract", "table") and ready:
            output = fields.pop("output", None)
            require(isinstance(output, dict) and identifier(output.get("as")), error)
            output = output.copy()
            name = output["as"]
            ref = "{{" + name + "}}"
            require(ref not in published and name not in reserved, error)
            if action == "extract":
                if kind == "text":
                    require(fields == {"selector": controls["total"]}, error)
                else:
                    table = controls["table"]
                    require(kind == "table" and fields.get("include_header") is True and
                            fields == dict(row_selector=table + " tbody tr", cell_selector="td",
                                           header_selector=table + " thead th", include_header=True), error)
            else:
                source = fields.pop("source", None)
                require(isinstance(source, str) and source in published, error)
                if kind == "select":
                    require(fields in ({"columns": ["id", "amount"]}, {"columns": ["amount", "id"]}), error)
                elif kind == "type_convert":
                    require(fields == {"columns": {"amount": "integer"}}, error)
                elif kind == "add_column":
                    cols = fields.get("columns")
                    require(set(fields) == {"columns"} and isinstance(cols, dict) and len(cols) == 1
                            and identifier(next(iter(cols))) and next(iter(cols.values())) == "all", error)
                else:
                    agg = fields.get("aggregations")
                    require(kind == "group" and set(fields) == {"by", "aggregations"}
                            and identifier(fields["by"]) and isinstance(agg, dict) and len(agg) == 1, error)
                    column = next(iter(agg))
                    require(identifier(column) and agg[column] == {"sum": "amount"}
                            and output.pop("from", None) in ("0." + column, "/0/" + column), error)
            require(set(output) == {"as"}, error)
            published[ref] = kind
        else:
            values = fields.get("value")
            require(i == len(steps)-1 and (action, kind) == ("write", "json")
                    and set(fields) == {"path", "value"} and fields["path"] == "accounts.json"
                    and isinstance(values, dict) and set(values) == {"rows", "total_text", "row_sum"}
                    and all(isinstance(v, str) and v in published for v in values.values())
                    and published[values["row_sum"]] == "group" and published[values["total_text"]] == "text"
                    and published[values["rows"]] in ("select", "type_convert"), error)
    require(steps[-1].get("action") == "write", "缺少最终导出")
    if issues:
        raise CandidateIssues(issues)


def probe(key, root):
    require(key.strip(), "缺少模型凭据")
    root.mkdir(parents=True, exist_ok=False)
    folder = root / "explore"
    proposed = {}

    def candidate(task, tools):
        def generate(path, request, queue, secret):
            answer = live.invoke(path, request, queue, secret, transport=PlanTransport)
            (folder / "answer.txt").write_text(answer, encoding="utf8")
            parsed = json.loads(answer, object_pairs_hook=ae._unique)
            require(isinstance(parsed, dict) and set(parsed) == {"plan", "rows", "verdict", "delta"},
                    "模型未提交完整计划和探索结论")
            proposed["plan"] = parsed.pop("plan")
            return json.dumps(parsed, ensure_ascii=False)

        observed = ObservedPage(tools._page, folder)
        export = ae._candidate(folder, task, observed, key, generate)
        before, after = observed.snapshots[0], observed.snapshots[-1]
        require(not before["headers"] and after["headers"] and after["total_text"]
                and before["controls"]["inputs"] == after["controls"]["inputs"]
                and before["controls"]["button"] == after["controls"]["button"], "缺少登录前后观测")
        proposed.update(task=task, controls=after["controls"])
        return export

    with patch.dict(os.environ, {name: "false" for name in live.TRACING}), \
            sync_playwright() as playwright, closing(playwright.chromium.launch()) as browser:
        exploration = ev.run_case(browser, "baseline", folder, candidate)
    return finish_candidate(key, root, proposed, exploration)


def normalize_reversed_steps(plan):
    """Only undo observed, unambiguous inversions before strict approval."""
    require(isinstance(plan, dict) and isinstance(plan.get("steps"), list), "计划或步骤格式不符")
    steps = plan["steps"].copy()
    changes = []
    for index, step in enumerate(steps):
        require(isinstance(step, dict), f"第 {index+1} 步必须是对象")
        action, kind = step.get("action"), step.get("type")
        if (action, kind) in (("goto", "navigate"), ("fill", "element"), ("click", "element")):
            changes.append(dict(index=index+1, action=action, type=kind))
            steps[index] = dict(step, action=kind, type=action)
    return dict(plan, steps=steps), changes


def finish_candidate(key, root, proposed, exploration):
    report = dict(ok=False, model=live.MODEL, exploration=exploration, human_interventions=0,
                  cases={}, skipped=["baseline", "seed", "defect"])
    if exploration["ok"]:
        try:
            plan, report["reversed_steps"] = normalize_reversed_steps(proposed["plan"])
            proposed = dict(proposed, plan=plan)
            try:
                approve(**proposed)
            except CandidateIssues as rejection:
                report["initial_error"] = str(rejection)
                proposed = repair_candidate(key, root, proposed, rejection.issues)
                approve(**proposed)
                report["corrected_steps"] = [item["index"] for item in rejection.issues]
            report.update(replay_approved(root, **proposed))
        except ValueError as error:
            report["error"] = str(error)
    ev._save(root, "report", report)
    return report


def main():
    if not sys.stdin.isatty():
        raise SystemExit("仅支持交互终端。")
    logging.disable(logging.CRITICAL)
    root = ev.ROOT / ".keygen/account-plan-real" / uuid4().hex
    key = getpass("Test key: ")
    print(root, flush=True)
    report = probe(key, root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
