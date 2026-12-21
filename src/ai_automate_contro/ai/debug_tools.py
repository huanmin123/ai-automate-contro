from __future__ import annotations

from pathlib import Path
from typing import Any

from ai_automate_contro.debug.failure_diagnosis import candidate_evidence, claim_attempt
from ai_automate_contro.debug.failure_prepare import prepare_failure_debug_workspace
from ai_automate_contro.debug.workspace import create_debug_workspace, inject_debug_steps, list_debug_workspaces
from ai_automate_contro.ai import debug_fill_fix, debug_fix
from ai_automate_contro.debug.workspace_io import (
    read_debug_manifest,
    reset_injected_file_to_source,
)
from ai_automate_contro.ai.plan_tools import validate_plan_tool
from ai_automate_contro.support.paths import path_from_text
from ai_automate_contro.support.utils import dict_get


AI_DEBUG_NEXT_ACTIONS = [
    "后续 workspace 使用本次返回的 workspace.root。先核对失败证据和副本，只有确需复现且获准才运行诊断。",
    "支持候选时用 propose_debug_fix 预览，核对 analysis.output_dir 和失败步骤。获准后用 apply=true、run_after_apply=false 修复副本。",
    "确认 applied 和 validation.ok 均为 true。其他修复用 patch_debug_workspace_json 最小修改并用 validate_debug_plan 校验。",
    "校验通过且获准复验后单独调用 run_debug_plan，按副本 result.plan_path 读取其 output/ 下的产物。",
]


def create_debug_workspace_tool(
    project_root: str | Path,
    plan_path: str | Path,
    *,
    name: str | None = None,
) -> dict[str, Any]:
    workspace = create_debug_workspace(plan_path, project_root, name=name)
    return {
        "ok": True,
        "workspace": workspace.to_dict(),
    }


def list_debug_workspaces_tool(plan_path: str | Path) -> dict[str, Any]:
    return {
        "ok": True,
        "workspaces": list_debug_workspaces(plan_path),
    }


def inject_debug_steps_tool(
    workspace: str | Path,
    *,
    presets: list[str],
    message: str | None = None,
    browser: str | None = None,
    page: str | None = None,
    desktop: str | None = None,
    position: str = "end",
    step: int | None = None,
) -> dict[str, Any]:
    result = inject_debug_steps(
        workspace,
        presets=presets,
        message=message,
        browser=browser,
        page=page,
        desktop=desktop,
        position=position,
        step=step,
    )
    return {
        "ok": True,
        "result": result.to_dict(),
    }


def prepare_failure_debug_workspace_tool(
    project_root: str | Path,
    plan_path: str | Path,
    *,
    analyze_latest_run_failure: Any,
    output_dir: str | Path | None = None,
    name: str | None = None,
    include_manual_confirm: bool = False,
) -> dict[str, Any]:
    return prepare_failure_debug_workspace(
        project_root,
        plan_path,
        analyze_latest_run_failure=analyze_latest_run_failure,
        validate_plan=validate_plan_tool,
        output_dir=output_dir,
        name=name,
        include_manual_confirm=include_manual_confirm,
        recommended_next_actions=AI_DEBUG_NEXT_ACTIONS,
    )


def propose_debug_fix_tool(
    project_root: str | Path,
    *,
    workspace: str | Path,
    analyze_latest_run_failure: Any,
    patch_debug_workspace_json: Any,
    validate_debug_plan: Any,
    generate_debug_patch_result: Any,
    run_debug_plan: Any,
    user_hint: str = "",
    apply: bool = False,
    run_after_apply: bool = False,
    run_name: str | None = None,
) -> dict[str, Any]:
    workspace_root = path_from_text(workspace).resolve()
    manifest = read_debug_manifest(workspace_root)
    source_plan_path = Path(manifest["source_copy_dir"]).resolve() / "plan.json"
    original_plan_path = Path(manifest["plan_path"]).resolve()
    analysis = analyze_latest_run_failure(
        original_plan_path,
        log_lines=40,
        event_lines=80,
    )
    diagnosis = analysis["diagnosis"]
    rejection = None
    try:
        is_fill = debug_fill_fix.is_fill_workspace(workspace_root, analysis, source_plan_path)
        if is_fill:
            proposals = debug_fill_fix.fill_proposals(workspace_root, manifest, analysis, user_hint)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        rejection = f"{type(exc).__name__}: {exc}"
        proposals = []
    else:
        if diagnosis["kind"] != "locator":
            rejection = diagnosis["reason"]
            proposals = []
        elif not is_fill:
            proposals = debug_fix.build_debug_fix_proposals(
                candidate_evidence(analysis), source_plan_path, user_hint=user_hint,
            )
    selected = proposals[0] if proposals else None
    result: dict[str, Any] = {
        "ok": bool(proposals),
        "diagnosis": diagnosis,
        "workspace": str(workspace_root),
        "analysis": {
            "status": analysis.get("status"),
            "output_dir": analysis.get("output_dir"),
            "failed_step": analysis.get("failed_step"),
            "plan_context": analysis.get("plan_context"),
            "hints": analysis.get("hints"),
            "error": analysis.get("error"),
        },
        "proposals": proposals,
        "selected": selected,
        "applied": False,
        "notes": [
            "自动修复只修改调试副本，在 output/debug/ 保留尝试记录与补丁。",
            "生成的 patch 经过明确审批并应用前，原始 plan 不会改变。",
        ],
    }
    if not proposals:
        result["next_actions"] = [diagnosis["next_action"]]
        result["reason"] = rejection or "无法从失败证据中推断出受支持的自动修复候选。"
        return result
    auto_apply_gate = debug_fix.auto_apply_gate(proposals, user_hint=user_hint)
    result["auto_apply_gate"] = auto_apply_gate
    if not apply:
        result["next_actions"] = [
            "检查 selected.operation 和 selected.reason。",
            "用 propose_debug_fix 且 apply=true，把干净修复候选写入 injected-plan/。",
            "把 patch.diff 应用回原始 plan 前，先校验并运行调试 plan。",
        ]
        return result
    if not auto_apply_gate["ok"]:
        result.update(
            {
                "ok": False,
                "applied": False,
                "reason": auto_apply_gate["reason"],
                "next_actions": [
                    "提供更明确的 user_hint，说明目标字段、按钮、文本或期望 selector。",
                    "检查 proposals，并用 patch_debug_workspace_json 做明确的最小修改。",
                    "生成或应用 patch 前，先运行并校验调试 plan。",
                ],
            }
        )
        return result

    selected_operations = debug_fix.selected_patch_operations(selected)
    if not selected_operations:
        result.update(
            {
                "ok": False,
                "applied": False,
                "reason": "选中的修复候选没有可应用的 JSON patch operation。",
            }
        )
        return result

    try:
        marker = claim_attempt(workspace_root, manifest, analysis, selected_operations)
    except FileExistsError as exc:
        result.update(
            ok=False, duplicate=True, attempt_path=exc.filename,
            reason="同一失败现场与修复方案已有尝试记录，未重写或自动复跑。",
            next_actions=["核实上次尝试的副本和运行结果，需要时显式调用 run_debug_plan 复验。"],
        )
        return result
    except (OSError, ValueError) as exc:
        result.update(ok=False, reason=f"{type(exc).__name__}: {exc}",
                      next_actions=["核对原件、快照、现场和尝试记录。"])
        return result
    result["attempt_path"] = str(marker)
    reset_injected_file_to_source(manifest, "plan.json")
    patch_result = patch_debug_workspace_json(
        workspace_root,
        root="injected-plan",
        relative_path="plan.json",
        operations=selected_operations,
    )
    debug_fix.append_debug_fix_note(workspace_root, selected)
    validation = validate_debug_plan(project_root, workspace=workspace_root)
    patch = generate_debug_patch_result(workspace_root)
    result.update(
        {
            "ok": bool(validation.get("ok")),
            "applied": True,
            "patch_result": patch_result,
            "validation": validation,
            "patch": patch,
            "next_actions": [
                "Run run_debug_plan to verify the clean fix candidate.",
                "Inspect patch.diff before asking the user for approval.",
                "Only call apply_debug_patch_after_approval after explicit user approval.",
            ],
        }
    )
    if run_after_apply and validation.get("ok"):
        result["debug_run"] = run_debug_plan(
            project_root,
            workspace=workspace_root,
            run_name=run_name or "debug-fix-candidate",
        )
    elif run_after_apply:
        result["debug_run"] = {
            "ok": False,
            "error": "Debug plan was not run because validation failed.",
        }
    return result
