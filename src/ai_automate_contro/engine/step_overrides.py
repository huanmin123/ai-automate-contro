from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any

from ai_automate_contro.engine.template import FULL_PLACEHOLDER_RE, render_value
from ai_automate_contro.support.platforms import platform_override_key


# Values are ordered from the base step to the most specific override. Values
# supplied by a whole-table template have already been resolved once.
_Values = list[tuple[Any, bool]]


class DeferredStep(dict[str, Any]):
    """Keep the original field values until a control expression or child step runs."""

    def __init__(self, fields: dict[str, _Values]) -> None:
        super().__init__((key, _merge_values(values, None)) for key, values in fields.items())
        self.fields = fields


def render_platform_step(
    step: dict[str, Any],
    variables: dict[str, Any],
    get_platform: Callable[[dict[str, Any]], str],
) -> dict[str, Any]:
    # Select a key before merging branch parameters. A parent trigger can
    # contribute to the same key as the child's own override table.
    if isinstance(step, DeferredStep):
        sources = step.fields.get("platform_overrides", [])
    else:
        sources = [(step.get("platform_overrides", {}), False)]
    tables: _Values = []
    for table, resolved in sources:
        if not resolved and isinstance(table, str):
            table = render_value(table, variables)
            resolved = True
        if not isinstance(table, Mapping):
            raise ValueError("platform_overrides 必须是对象，键为平台名，值为要覆盖的 step 字段。")
        tables.append((table, resolved))
    branches = _fields(tables)
    key = platform_override_key(branches, get_platform(step)) if branches else None
    selected = branches[key] if key is not None else []
    if any(not isinstance(value, Mapping) for value, _ in selected):
        raise ValueError(f"platform_overrides.{key} 必须是对象。")
    return _merge_step(step, selected, variables)


def merge_platform_override(step: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a static variant for validation, without evaluating templates."""
    return _merge_step(step, [(override, False)], None)


def _merge_step(
    step: dict[str, Any], overrides: _Values, variables: dict[str, Any] | None
) -> dict[str, Any]:
    action = step["action"]
    fields = step.fields.copy() if isinstance(step, DeferredStep) else _fields([(step, False)])
    for override, resolved in overrides:
        if "action" in override and override["action"] != action:
            raise ValueError("platform_overrides 不允许切换 action，只能覆盖同一 action 的参数")
        for key, value in override.items():
            fields[key] = [*fields.get(key, []), (value, resolved)]
    fields.pop("platform_overrides", None)
    if variables is not None and action in {"if", "foreach", "retry", "trigger"}:
        return DeferredStep(fields)

    merged = {}
    for key, values in fields.items():
        if key == "trigger" and action in {"event", "dialog"}:
            # The child may select another override before it renders its fields.
            if variables is not None and all(isinstance(v, Mapping) for v, _ in values):
                merged[key] = DeferredStep(_fields(values))
            else:
                merged[key] = _merge_values(values, None)
        else:
            merged[key] = _merge_values(values, variables)
    return merged


def render_step_field(step: dict[str, Any], key: str, variables: dict[str, Any]) -> Any:
    if isinstance(step, DeferredStep) and key in step.fields:
        return _merge_values(step.fields[key], variables)
    return render_value(step.get(key), variables)


def _fields(objects: _Values) -> dict[str, _Values]:
    fields: dict[str, _Values] = {}
    for obj, resolved in objects:
        for key, item in obj.items():
            fields.setdefault(key, []).append((item, resolved))
    return fields


def _merge_values(values: _Values, variables: dict[str, Any] | None) -> Any:
    # A scalar or array replaces everything before it. Only a whole-value
    # template can contribute additional object fields to an override.
    if len(values) == 1:
        value, resolved = values[0]
        return deepcopy(value) if resolved or variables is None else render_value(value, variables)

    objects: _Values = []
    for value, resolved in reversed(values):
        if not resolved and variables is not None and isinstance(value, str) and FULL_PLACEHOLDER_RE.fullmatch(value):
            value = render_value(value, variables)
            resolved = True
        if not isinstance(value, Mapping):
            if objects:
                break
            return deepcopy(value) if resolved or variables is None else render_value(value, variables)
        objects.append((value, resolved))
    objects.reverse()
    return {key: _merge_values(items, variables) for key, items in _fields(objects).items()}
