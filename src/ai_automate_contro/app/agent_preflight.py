"""Static checks for non-interactive agent-run, before reserving an output directory."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ai_automate_contro.engine.actions.control_flow import RESERVED_OUTPUT_VARIABLES
from ai_automate_contro.engine.executor import _build_builtin_variables, _should_wait_for_inspection
from ai_automate_contro.engine.step_overrides import merge_platform_override
from ai_automate_contro.plans.config import load_plan_config
from ai_automate_contro.plans.loader import load_plan
from ai_automate_contro.plans.validator import validate_plan_file
from ai_automate_contro.support.paths import path_from_text


def _scalar_type(value: Any) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return "number"
    return None


def _check_step(step: dict[str, Any], package: Path, checked: set[Path]) -> None:
    action = step["action"]
    if action in {"manual_confirm", "ai", "command"}:
        raise ValueError(f"agent-run 禁止执行 action：{action}")

    # Validation checks static paths, cycles and execution lines. Inspect merged
    # variants too: a partial event.trigger override can replace just the path.
    overrides = step.get("platform_overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("agent-run 无法静态解析 platform_overrides")
    for override in overrides.values():
        _check_step(merge_platform_override(step, override), package, checked)

    if action in {"event", "dialog"} and "trigger" in step:
        _check_step(step["trigger"], package, checked)
    if action == "if":
        for branch in ("then", "else"):
            for child in step.get(branch, []):
                _check_step(child, package, checked)
    if action in {"foreach", "retry", "trigger"}:
        for child in step.get("steps", []):
            _check_step(child, package, checked)
    if action == "run_sub_plan" or (action == "trigger" and step.get("path")):
        path = (package / path_from_text(step["path"])).resolve()
        if not path.is_relative_to(package) or path.name == "plan.json" or not path.name.endswith("-plan.json"):
            raise ValueError(f"无效的子计划路径：{path}")
        if path not in checked:
            for child in load_plan(path)["steps"]:
                _check_step(child, package, checked)
            checked.add(path)


def preflight(entry: Path, project_root: Path, variables: dict[str, Any]) -> dict[str, Any]:
    plan, _ = preflight_with_types(entry, project_root, variables)
    return plan


def preflight_with_types(
    entry: Path, project_root: Path, variables: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    if entry.is_dir():
        raise ValueError("--file 必须指定 plan.json 文件")
    validation = validate_plan_file(entry, project_root)
    if not validation.ok:
        raise ValueError("\n".join(issue.format() for issue in validation.errors))

    package = validation.plan_path.parent
    config = load_plan_config(project_root, package)
    if _should_wait_for_inspection(config):
        raise ValueError("agent-run 不允许启用 post_run_inspection.enabled")
    plan = load_plan(validation.plan_path)
    declared = plan.get("variables", {})
    if not isinstance(declared, dict):
        raise ValueError("主计划 variables 必须是 JSON 对象")
    builtins = _build_builtin_variables(project_root, package, package / "output", config, {}, {})
    reserved = builtins.keys() | RESERVED_OUTPUT_VARIABLES
    variable_types = {
        name: kind for name, default in declared.items()
        if name not in reserved and (kind := _scalar_type(default)) is not None
    }
    for name, value in variables.items():
        if name in reserved:
            raise ValueError(f"禁止覆盖运行时内置变量：{name}")
        if name not in declared:
            raise ValueError(f"主计划未声明变量：{name}")
        if name not in variable_types or _scalar_type(value) is None:
            raise ValueError(f"变量只允许字符串、布尔值和有限数值：{name}")
        if variable_types[name] != _scalar_type(value):
            raise ValueError(f"变量类型不匹配：{name}")
        if isinstance(value, str) and "{{" in value:
            raise ValueError(f"外部变量值禁止包含模板起始符 {{{{：{name}")

    checked: set[Path] = set()
    for step in plan["steps"]:
        _check_step(step, package, checked)
    return plan, variable_types
