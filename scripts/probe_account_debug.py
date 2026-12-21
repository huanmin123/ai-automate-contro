"""Single synthetic selector regression. Only a verified debug copy may produce a diff."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
from unittest.mock import patch

from playwright.sync_api import TimeoutError as BrowserTimeout

import account_eval as ev
import account_plan_replay as replay
from account_agent_eval import _unique
from account_plan_repair import RepairTransport, request_correction
from probe_account_plan import approve, require
from ai_automate_contro.ai.debug_selector_fix import (
    build_debug_fix_proposals, rank_selector_proposals, selector_auto_apply_gate,
)
from ai_automate_contro.ai.debug_workspace_tools import patch_debug_workspace_json_tool, validate_debug_plan_tool
from ai_automate_contro.ai.terminal_tools import analyze_latest_run_failure_tool
from ai_automate_contro.debug.workspace_lifecycle import create_debug_workspace
from ai_automate_contro.debug.workspace_patching import generate_debug_patch
from ai_automate_contro.engine.actions import failure_capture


class DebugTransport(RepairTransport):
    prompt = """修复合成登录页失效的输入定位。根据目标标签和可见输入选择唯一的新定位。
列出所有依赖旧定位的步骤编号，按升序排列，包含等待和填写。只返回 JSON 对象，
字段 selector 为带 # 的新定位字符串，steps 为从 1 开始的整数数组。不要解释或调用工具。"""


def changed_page(case):
    html = original_page(case)
    require(html.count('id="account"') == html.count('#account"') == 1, "账户页已变化")
    return html.replace('id="account"', 'id="login-account"').replace('#account"', '#login-account"')


original_page = ev._page


def observe_failure(state, *, step_number, error, **kwargs):
    session, = state.sessions.values()
    page = session.require_page()
    target = page.get_by_label("Account", exact=True)
    require(target.count() == 1 and target.is_visible(), "账户控件不唯一或不可见")
    identifier = target.get_attribute("id")
    require(identifier and re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]*", identifier), "无简单 ID")
    selector = "#" + identifier
    require(page.locator("#account").count() == 0 and page.locator(selector).count() == 1,
            "旧定位仍在或新 ID 不唯一")
    inputs = page.locator("input:visible").evaluate_all(
        "els => els.map(el => ({selector:'#'+el.id,label:el.labels[0].textContent.trim()}))")
    require(inputs == [dict(selector=selector, label="Account"), dict(selector="#password", label="Password"),
                       dict(selector="#token", label="Token")], "合成候选不符")
    return dict(run=str(state.output_dir), url=page.url, step=step_number, timeout=isinstance(error, BrowserTimeout),
                inputs=inputs, selector=selector, html_sha256=sha256(page.content().encode()).hexdigest())


def diagnose(root, candidate, task, controls):
    native = failure_capture.capture_failure_state
    observations = []

    def capture(state, **kwargs):
        native(state, **kwargs)
        observations.append(observe_failure(state, **kwargs))

    with patch.object(failure_capture, "capture_failure_state", capture):
        result = replay._run_case(root / "original", "baseline", candidate, task, controls)
    ev._save(root, "failure", dict(result=result, observations=observations))
    require(not result["ok"] and len(observations) == 1, result["error"] or "未复现定位故障")
    observed = observations[0]
    path = root / "original/plans/accounts/plan.json"
    output = path.parent / "output"
    run = Path(observed["run"])
    require(observed["url"] == task["url"] and observed["step"] == 3 and observed["timeout"]
            and run.parent == output and path.read_bytes() == candidate, "不是本次账户定位超时")
    for name in ("posts", "rejected"):
        require(json.loads((output / f"evaluation/{name}.json").read_bytes()) == [], "失败时存在提交或拒绝")
    analysis = analyze_latest_run_failure_tool(path, output_dir=run)
    verify_analysis(path, observed, analysis)
    return path, observed, analysis


def verify_analysis(path, observed, analysis):
    run = Path(observed["run"])
    require(analysis["status"] == "failed" and Path(analysis["plan_path"]) == path
            and Path(analysis["output_dir"]) == run and analysis["failed_step"]["step"] == 3
            and analysis["plan_context"]["step_number"] == 3
            and analysis["plan_context"]["failed_step"] == json.loads(path.read_bytes())["steps"][2]
            and len(analysis["dom_summaries"]) == 1, "缺少本次失败证据")
    summary, = analysis["dom_summaries"]
    html = Path(summary["path"])
    require(not summary["truncated"] and html.parent == run / "failure-html"
            and sha256(html.read_text(encoding="utf8").encode()).hexdigest() == observed["html_sha256"]
            and [e["selector_hint"] for e in summary["elements"] if e["tag"] == "input"]
            == [item["selector"] for item in observed["inputs"]], "失败 HTML 与当前页面不符")


def select_fix(key, root, observed, analysis, source, hint, affected):
    if affected[0]["action"] == "wait":
        proposals = build_debug_fix_proposals(analysis, source, user_hint=hint)
    else:
        proposals = rank_selector_proposals(analysis, observed["step"], "#account", user_hint=hint)
    gate = selector_auto_apply_gate(proposals, user_hint=hint)
    ev._save(root, "gate", dict(proposals=proposals, gate=gate))
    require(gate["ok"], gate["reason"])
    selector = proposals[0]["to"]
    require(selector == observed["selector"], "候选与实际控件不符")
    payload = dict(target=hint, failure="selector_timeout", old_selector="#account",
                   steps=affected, inputs=observed["inputs"])
    answer = request_correction(key, payload, transport=DebugTransport)
    with (root / "answer.txt").open("x", encoding="utf8") as file:
        file.write(answer)
    result = json.loads(answer, object_pairs_hook=_unique)
    require(result == dict(selector=selector, steps=[step["index"] for step in affected])
            and all(type(index) is int for index in result["steps"]), "模型定位或步骤不符")
    return result


def verify_copy(project, workspace, task, controls, fixed):
    path = workspace.injected_plan_dir / "plan.json"
    cases = {}
    for case in replay.CASES:
        if case == "baseline":
            item = replay._execute_case(project, case, path, task, controls)
        else:
            item = replay._run_case(workspace.root / "verification" / case, case, fixed, task, controls)
        cases[case] = item
        require(item["ok"], item["error"] or "复跑评分未通过")
    require(list(cases) == ["baseline", "seed", "defect"] and path.read_bytes() == fixed, "缺例或计划漂移")
    return cases


def probe(key, root, candidate, task, controls, *, hint):
    """Trusted caller supplies only a verified synthetic account fixture and original sealed bytes."""
    root = root.resolve()
    root.mkdir(parents=True)
    require(hint == "Account" and controls["inputs"]["Account"] == "#account", "需要明确的合成账户目标")
    plan = json.loads(candidate, object_pairs_hook=_unique)
    approve(plan, task, controls)
    affected = [dict(index=i, action=s["action"], type=s["type"]) for i, s in enumerate(plan["steps"], 1)
                if s.get("selector") == "#account"]
    direct = [dict(index=3, action="element", type="fill")]
    waited = [dict(index=3, action="wait", type="selector"), dict(index=4, action="element", type="fill")]
    require(affected in (direct, waited), "原计划步骤不符")
    project = root / "original"
    with patch.object(ev, "_page", changed_page):
        path, observed, analysis = diagnose(root, candidate, task, controls)
        workspace = create_debug_workspace(path, project, name="account")
        source = workspace.source_copy_dir / "plan.json"
        injected = workspace.injected_plan_dir / "plan.json"
        require(source.read_bytes() == injected.read_bytes() == candidate, "初始副本不符")
        fix = select_fix(key, root, observed, analysis, source, hint, affected)
        operations = [dict(op="replace", path=["steps", i-1, "selector"], value=fix["selector"])
                      for i in fix["steps"]]
        patch_debug_workspace_json_tool(workspace.root, operations=operations)
        fixed = injected.read_bytes()
        for i in fix["steps"]:
            plan["steps"][i-1]["selector"] = fix["selector"]
        require(json.loads(fixed, object_pairs_hook=_unique) == plan, "改动超出定位范围")
        updated = deepcopy(controls)
        updated["inputs"]["Account"] = fix["selector"]
        approve(plan, task, updated)
        validation = validate_debug_plan_tool(project, workspace=workspace.root)
        require(validation["ok"], str(validation))
        cases = verify_copy(project, workspace, task, updated, fixed)
    require(path.read_bytes() == source.read_bytes() == candidate, "原计划或快照变化")
    diff = generate_debug_patch(workspace.root)
    require(diff.changed_files == ["plan.json"] and not diff.applied and diff.patch_path.stat().st_size
            and path.read_bytes() == source.read_bytes() == candidate, "补丁范围或状态不符")
    report = dict(ok=True, cases=cases, patch=str(diff.patch_path), applied=diff.applied,
                  original_sha256=sha256(candidate).hexdigest(), fixed_sha256=sha256(fixed).hexdigest())
    ev._save(root, "report", report)
    return report
