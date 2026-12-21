"""Evidence checks for a single failed browser fill in a prepared workspace."""
from hashlib import sha256
import json
from pathlib import Path
import re

from ai_automate_contro.ai.debug_selector_fix import rank_selector_proposals, selector_auto_apply_gate
from ai_automate_contro.debug.fill_binding import is_fill_failure, require_fill_binding
from ai_automate_contro.debug.failure_dom import FailureDomSummaryParser
from ai_automate_contro.support.utils import dict_get


def is_fill_workspace(root: Path, analysis: dict, source: Path) -> bool:
    if (root / "fill-binding.json").exists():
        return True
    context = analysis.get("plan_context") or {}

    def direct_fill(step):
        return dict_get(step, "action") == "element" and dict_get(step, "type") == "fill"

    if is_fill_failure(analysis):
        return True
    index = context.get("step_number")
    if type(index) is int and index > 0 and source.is_file():
        steps = dict_get(json.loads(source.read_bytes()), "steps")
        return isinstance(steps, list) and index <= len(steps) and direct_fill(steps[index - 1])
    return False


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def fill_proposals(root: Path, manifest: dict, analysis: dict, user_hint: str) -> list[dict]:
    page = require_fill_binding(root, manifest, analysis)
    evidence = dict_get(page, "fill_repair")
    check(isinstance(evidence, dict), "缺少唯一可编辑文本框的填写超时证据。")
    run = Path(analysis["output_dir"])
    result = json.loads((run / "result.json").read_bytes())
    plan_path = Path(manifest["plan_path"]).resolve()
    plan = json.loads(plan_path.read_bytes())
    digest = sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    check(analysis["status"] == result["status"] == "failed"
          and Path(result["output_dir"]) == run and Path(result["plan_path"]) == plan_path
          and Path(analysis["plan_path"]) == plan_path and result["started_at"] == evidence["started_at"]
          and result["failure_page_states"] == analysis["failure_page_states"]
          and result["failure_htmls"] == analysis["failure_htmls"]
          and digest.hexdigest() == evidence["plan_sha256"], "运行记录或执行计划版本不匹配。")
    context = analysis["plan_context"]
    failed = analysis["failed_step"]
    index = context["step_number"]
    check(type(index) is int and 1 <= index <= len(plan["steps"])
          and index == failed["step"] == failed["top_level_step"] == page["step"]
          and plan["automation_type"] == "browser", "只支持顶层浏览器填写步骤。")
    step = plan["steps"][index - 1]
    old, new = evidence["old_selector"], evidence["selector"]
    check(step == context["failed_step"] and failed["action"] == page["action"] == step["action"] == "element"
          and step["type"] == "fill" and step["selector"] == old and step["browser"] == page["browser"]
          and set(step) <= {"action", "type", "browser", "selector", "value", "description", "name"}
          and old != new and all(re.fullmatch(r"#[a-zA-Z][a-zA-Z0-9_-]*", s) for s in (old, new)),
          "填写步骤或定位与现场不一致。")
    check(user_hint.strip() and user_hint.strip() == evidence["label"], "请提供与现场关联标签一致的 user_hint。")
    summary, = analysis["dom_summaries"]
    html = Path(page["html"])
    raw = html.read_bytes()
    check(not summary["truncated"] and Path(summary["path"]) == html and html.parent == run / "failure-html"
          and sha256(raw).hexdigest() == evidence["html_sha256"], "失败 HTML 不完整或已改变。")
    # The tool preview contains at most 80 elements. Rank all of the bound HTML.
    parser = FailureDomSummaryParser()
    parser.feed(raw.decode("utf-8"))
    parser.close()
    proposals = rank_selector_proposals({"dom_summaries": [{"elements": parser.elements}]},
                                        index, old, user_hint=user_hint)
    gate = selector_auto_apply_gate(proposals, user_hint=user_hint)
    check(gate["ok"], gate["reason"])
    selected = proposals[0]
    element = selected["evidence"]
    check(selected["to"] == new and element["tag"] == "input"
          and element["attrs"].get("name") == old[1:]
          and element["attrs"].get("type", "text").lower() == "text", "首选定位与现场输入框不匹配。")
    return [selected]
