"""Bind an automatic fix to one failure scene and one attempted patch."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any

from ai_automate_contro.debug.failure_dom import FailureDomSummaryParser
from ai_automate_contro.debug.fill_binding import _check_path
from ai_automate_contro.debug.run_artifacts import read_json_if_exists
from ai_automate_contro.engine.desktop.input_resolution import _element_locator, _window_query
from ai_automate_contro.engine.desktop.locators import ELEMENT_LOCATOR_FIELDS, WINDOW_QUERY_FIELDS


def _insufficient(reason: str) -> dict:
    return {"kind": "insufficient_evidence", "reason": reason,
            "next_action": "核对失败动作、原始错误和对应现场，补足证据后重新分析。"}


def _business_error(step: dict, error: str) -> bool:
    action, kind = step.get("action"), step.get("type")
    if "actual=" not in error or ("expected" not in error and "_count=" not in error):
        return False
    if action == "assert" and kind in ("text", "value", "count", "attribute", "url", "title", "css"):
        return error.lower().startswith(f"{kind} assertion failed.")
    if action == "wait" and kind in ("text", "count"):
        return error.startswith(f"wait_for_{kind} 失败。")
    return action == "desktop_assert" and kind == "element" and error.startswith(
        ("桌面控件文本断言失败：", "桌面控件数量断言失败：", "桌面控件属性断言失败：")
    )


def diagnose_failure(analysis: dict[str, Any]) -> dict:
    failed = analysis.get("failed_step") or {}
    step = analysis["plan_context"].get("failed_step") or {}
    error = analysis["error"]
    if (analysis["status"] != "failed" or not isinstance(step, dict) or not error
            or type(failed.get("step")) is not int or failed["step"] < 1
            or not isinstance(failed.get("action"), str) or failed["action"] != step.get("action")
            or (failed.get("error") and error != failed["error"])):
        return _insufficient("缺少一致的失败状态、执行步骤、动作或错误。")
    if _business_error(step, error):
        return {"kind": "business_mismatch", "reason": error,
                "next_action": "核对输入和业务结果，保留断言、比较方式和期望值。"}

    # The analysis reads the base plan. It cannot reconstruct run-time override variables.
    overrides = step.get("platform_overrides", {})
    target_fields = {"type", "state", "browser", "page", "selector", "index", "desktop", "target",
                     "frame_selector", "frame_name", "frame_url", "frame_url_contains", "frame_index"}
    if failed["action"].startswith("desktop_"):
        target_fields |= WINDOW_QUERY_FIELDS | ELEMENT_LOCATOR_FIELDS | {"profile", "app_profile"}
    if not isinstance(overrides, dict) or any(
        not isinstance(branch, dict) or target_fields.intersection(branch) for branch in overrides.values()
    ):
        return _insufficient("无法从基础计划确认平台覆盖后实际执行的定位目标。")
    run = Path(analysis["output_dir"])
    if failed["action"].startswith("desktop_"):
        return _desktop_failure(analysis, run, step, failed, error)
    return _browser_failure(analysis, run, step, failed, error)


def _browser_failure(analysis: dict, run: Path, step: dict, failed: dict, error: str) -> dict:
    action = step["action"], step.get("type")
    selector = step.get("selector")
    if not (isinstance(selector, str) and selector and step.get("browser")
            and not any(key.startswith("frame_") for key in step)
            and ((action == ("wait", "selector") and step.get("state", "visible") in ("visible", "attached")
                  and error.startswith("Locator.wait_for: Timeout")
                  and any(f"waiting for locator({quoted})" in error
                          for quoted in (repr(selector), json.dumps(selector, ensure_ascii=False))))
                 or (action == ("element", "fill") and error.startswith("Locator.fill: Timeout")))
            and "locator resolved to" not in error):
        return _insufficient("缺少可归因于定位未命中的浏览器错误。")

    pages = []
    for raw in analysis["failure_page_states"]:
        path = Path(raw).resolve()
        if path.parent != run / "failure-page-state":
            continue
        try:
            page = read_json_if_exists(path)
        except (OSError, ValueError) as exc:
            return _insufficient(f"{type(exc).__name__}: {exc}")
        if (isinstance(page, dict) and page.get("step") == failed["step"]
                and page.get("action") == failed["action"] and page.get("browser") == step["browser"]
                and page.get("page") and (not step.get("page") or page["page"] == step["page"])):
            pages.append((path, page))
    if len(pages) != 1:
        return _insufficient("无法唯一确定失败动作所在的页面。")
    path, page = pages[0]
    dom = [item for item in analysis["dom_summaries"] if item["path"] == page.get("html")]
    if (len(dom) != 1 or Path(dom[0]["path"]).parent != run / "failure-html"
            or not dom[0]["elements"] or dom[0]["truncated"]
            or any(item.get("selector_hint") == selector for item in dom[0]["elements"])):
        return _insufficient("缺少对应的完整 DOM 或原定位仍出现在现场。")
    if action == ("element", "fill"):
        binding = page.get("fill_repair")
        if not isinstance(binding, dict) or binding.get("old_selector") != selector:
            return _insufficient("缺少可绑定的填写定位证据。")
    return {"kind": "locator", "reason": "定位超时且失败页面存在可核对的 DOM。",
            "next_action": "核对页面目标和候选，再按定位门禁决定是否修复。",
            "page_state": str(path), "html": page["html"]}


def _desktop_failure(analysis: dict, run: Path, step: dict, failed: dict, error: str) -> dict:
    matches = [item for item in analysis["desktop_diagnostics"]
               if item["step"] == failed["step"] and item["action"] == step["action"]
               and step.get("desktop") and item["desktop"] == step["desktop"]
               and Path(item["path"]).resolve().parent == run / "failure-desktop-state"]
    if (len(analysis["desktop_diagnostics"]) != len(analysis["failure_desktop_states"])
            or len(matches) != 1 or matches[0]["error"] != error):
        return _insufficient("无法唯一确定失败动作对应的桌面会话与错误。")
    item = matches[0]
    if step.get("profile") or step.get("app_profile"):
        return _insufficient("无法从基础计划确认桌面应用配置合并后的定位目标。")
    if error.startswith(("等待桌面控件超时：", "桌面控件断言失败：", "desktop_capture.screenshot target=element 未找到控件")):
        target = "element"
    elif error.startswith(("等待窗口超时：", "桌面窗口断言失败：", "desktop_capture.screenshot target=window 未找到窗口")):
        target = "window"
    else:
        return _insufficient("桌面错误不能确认定位未命中。")
    evidence = item[target]
    try:
        query = _window_query(step)
        if target == "element":
            if (evidence["window_query"] != query or evidence["locator"] != _element_locator(step)
                    or (item["window"]["query"] and item["window"]["query"] != query)):
                return _insufficient("桌面控件或所在窗口与失败步骤不一致。")
        elif evidence["query"] != query:
            return _insufficient("桌面窗口与失败步骤不一致。")
        # Summaries coerce missing and malformed counts to zero. Check the original field.
        raw = read_json_if_exists(Path(item["path"]))
        if not isinstance(raw, dict):
            return _insufficient("桌面原始诊断已不存在。")
        diagnostics = raw.get("diagnostics")
        original = diagnostics.get(target) if isinstance(diagnostics, dict) else None
        if not isinstance(original, dict):
            original = raw.get(f"{target}_diagnostics")
        count = original.get("match_count") if isinstance(original, dict) else None
    except (OSError, ValueError) as exc:
        return _insufficient(f"{type(exc).__name__}: {exc}")
    if (type(count) is not int or count != 0 or re.search(r"\bmatches=[1-9]\d*\b", error)
            or evidence["match_count"] or evidence["matches"] or not evidence["near_matches"]
            or "state=not_exists" in error or evidence["error"] or evidence["skipped"]):
        return _insufficient("没有对应的桌面定位未命中和相近目标证据。")
    return {"kind": "locator", "reason": "本次桌面定位未命中，存在相近目标。",
            "next_action": "核对桌面定位和相近目标，再检查候选置信度。",
            "desktop_state": item["path"], "target": target}


def candidate_evidence(analysis: dict) -> dict:
    """Keep the full tool report intact while isolating proposal ranking."""
    diagnosis = analysis["diagnosis"]
    dom = []
    if "html" in diagnosis:
        # Tool summaries expose only the first 80 elements. Every competitor must enter ranking.
        parser = FailureDomSummaryParser()
        parser.feed(Path(diagnosis["html"]).read_text(encoding="utf8"))
        parser.close()
        current = analysis["plan_context"]["failed_step"]["selector"]
        if not any(element["selector_hint"] == current for element in parser.elements):
            dom.append({"elements": parser.elements})
    desktop = []
    for item in analysis.get("desktop_diagnostics", []):
        if item["path"] == diagnosis.get("desktop_state"):
            other = "element" if diagnosis["target"] == "window" else "window"
            desktop.append({**item, other: {}})
    return {**analysis, "dom_summaries": dom, "desktop_diagnostics": desktop}


def _canonical_operations(operations: list[dict]) -> list[dict]:
    # Only sibling object fields commute. Keep same-field, nested and array operations ordered.
    paths = [op["path"] for op in operations]
    if all(path and isinstance(path[-1], str) and path[:-1] == paths[0][:-1] for path in paths):
        return sorted(operations, key=lambda op: op["path"][-1])
    return operations


def claim_attempt(root: Path, manifest: dict, analysis: dict, operations: list[dict]) -> Path:
    original = Path(manifest["plan_path"]).resolve()
    source = root / "source-copy" / "plan.json"
    injected = root / "injected-plan" / "plan.json"
    if (root.parent != original.parent / "output" / "debug"
            or Path(manifest["source_copy_dir"]).resolve() != source.parent
            or Path(manifest["injected_plan_dir"]).resolve() != injected.parent
            or Path(manifest["notes_path"]).resolve() != root / "notes.md"
            or Path(manifest["patch_path"]).resolve() != root / "patch.diff"
            or injected.resolve() != injected):
        raise ValueError("调试工作区与原件路径不匹配。")
    for target in (injected, root / "notes.md", root / "patch.diff"):
        _check_path(target)
    snapshot = source.read_bytes()
    if snapshot != original.read_bytes():
        raise ValueError("原计划与 source-copy 快照不一致。")
    diagnosis = analysis["diagnosis"]
    evidence = {key: sha256(Path(diagnosis[key]).read_bytes()).hexdigest()
                for key in ("page_state", "html", "desktop_state") if key in diagnosis}
    record = {"source_sha256": sha256(snapshot).hexdigest(), "output_dir": analysis["output_dir"],
              "failed_step": analysis["failed_step"], "evidence": evidence,
              "operations": _canonical_operations(operations)}
    encoded = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    marker = root.parent / f"fix-{sha256(encoded).hexdigest()}.json"
    with marker.open("xb") as stream:
        stream.write(encoded)
    return marker
