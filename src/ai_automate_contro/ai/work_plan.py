from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from ai_automate_contro.plans.packages import resolve_plan_path


WORK_PLAN_STATUSES = {"pending", "in_progress", "completed"}
WORK_GOAL_STATUS_LABELS = {"active": "进行中", "blocked": "已阻塞", "completed": "已完成"}
MAX_WORK_PLAN_ITEMS = 12
MAX_WORK_PLAN_TITLE_CHARS = 120
MAX_WORK_PLAN_NOTE_CHARS = 180

# Bound only while the graph dispatches update_work_plan. CLI calls have no thread state.
previous_work_goal: ContextVar[dict[str, Any] | None] = ContextVar("previous_work_goal", default=None)


def merge_work_goal(
    items: list[dict[str, Any]], goal: dict[str, Any] | None, progress: dict[str, Any] | None,
) -> dict[str, Any] | None:
    from ai_automate_contro.ai.tool_schemas import WorkGoalArgs, WorkProgressArgs

    if not items:
        if goal is not None or progress is not None:
            raise ValueError("空步骤用于清空计划，不能同时提交 goal 或 progress。")
        return None
    snapshot = previous_work_goal.get()
    if goal is not None:
        snapshot = WorkGoalArgs.model_validate(goal).model_dump()
        snapshot.update(status="active", blocker="", evidence=[])
    if progress is None:
        return snapshot
    if not snapshot:
        raise ValueError("当前线程没有目标，请先提交 goal 和步骤。")
    change = WorkProgressArgs.model_validate(progress)
    if (change.status == "blocked") != bool(change.blocker.strip()):
        raise ValueError("目标阻塞时必须说明原因，其他状态须清空 blocker。")
    if goal is not None and change.status == "completed":
        raise ValueError("创建或替换目标时不能同时完成。完成已有目标只传 items 和 progress。")

    # Store proofs in the checkpoint's existing order, including gaps for partial updates.
    evidence = list(snapshot["evidence"])
    positions = {str(i + 1): i for i in range(len(snapshot["acceptance"]))}
    for key, proof in change.evidence.items():
        if key not in positions:
            raise ValueError(f"验收编号 {key!r} 无效，须使用 1 至 {len(positions)} 的编号字符串。")
        index = positions[key]
        if index >= len(evidence):
            evidence.extend([""] * (index + 1 - len(evidence)))
        evidence[index] = proof
    if change.status == "completed":
        if any(item["status"] != "completed" for item in items):
            raise ValueError("目标完成时所有步骤都须完成。")
        missing = [key for key, i in positions.items() if i >= len(evidence) or not evidence[i].strip()]
        if missing:
            raise ValueError(f"请在 progress.evidence 补齐验收编号 {', '.join(missing)} 的证据。")
    return dict(snapshot, status=change.status, blocker=change.blocker, evidence=evidence)


def normalize_work_plan_items(items: Any) -> list[dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError("work plan items 必须是列表。")
    normalized: list[dict[str, Any]] = []
    for raw_item in items[:MAX_WORK_PLAN_ITEMS]:
        if not isinstance(raw_item, dict):
            raise ValueError("work plan item 必须是对象。")
        title = _compact_text(raw_item.get("title") or raw_item.get("step"), limit=MAX_WORK_PLAN_TITLE_CHARS)
        if not title:
            raise ValueError("work plan item.title 不能为空。")
        status = str(raw_item.get("status") or "pending").strip()
        if status not in WORK_PLAN_STATUSES:
            raise ValueError("work plan item.status 只能是 pending、in_progress 或 completed。")
        note = _compact_text(raw_item.get("note"), limit=MAX_WORK_PLAN_NOTE_CHARS)
        item: dict[str, Any] = {"title": title, "status": status}
        if raw_item.get("complete_on") is not None:
            item["complete_on"] = raw_item["complete_on"]
        if note:
            item["note"] = note
        normalized.append(item)
    active_count = sum(1 for item in normalized if item["status"] == "in_progress")
    if active_count > 1:
        raise ValueError("work plan 最多只能有一个 in_progress 步骤。")
    return normalized


def advance_work_plan(
    items: list[dict[str, Any]], tool_name: str, arguments: dict[str, Any], result: dict[str, Any],
) -> list[dict[str, Any]] | None:
    """Advance one bound operation, never infer completion from its title."""
    index = next((i for i, item in enumerate(items) if item["status"] == "in_progress"), None)
    if index is None or not isinstance(result, dict) or result.get("ok") is not True:
        return None
    binding = items[index].get("complete_on")
    if not binding or binding.get("tool") != tool_name:
        return None
    evidence = result
    if tool_name == "validate_plan":
        if result.get("errors") != []:
            return None
    elif tool_name == "review_plan_quality":
        if result.get("passed") is not True or result.get("severity") != "pass":
            return None
    elif tool_name == "run_plan":
        evidence = result.get("result")
        if not isinstance(evidence, dict) or evidence.get("status") != "passed":
            return None
        output = evidence.get("output_dir")
        if not isinstance(output, str) or not output.strip():
            return None
    else:
        return None
    paths = [source.get("plan_path") for source in (binding, arguments, evidence)]
    if not all(isinstance(path, str) and path.strip() for path in paths):
        return None
    try:
        if len({resolve_plan_path(path) for path in paths}) != 1:
            return None
    except (OSError, ValueError, RuntimeError):
        # A failed path comparison cannot establish completion.
        return None
    updated = list(items)
    updated[index] = dict(items[index], status="completed")
    if index + 1 < len(items) and items[index + 1]["status"] == "pending":
        updated[index + 1] = dict(items[index + 1], status="in_progress")
    return updated


def normalize_work_plan_summary(summary: Any) -> str:
    return _compact_text(summary, limit=160)


def format_work_goal(goal: dict[str, Any] | None) -> str:
    if not goal:
        return ""
    status = WORK_GOAL_STATUS_LABELS[goal["status"]]
    lines = [f"目标（{status}）：{goal['objective']}"]
    if goal.get("blocker"):
        lines.append(f"阻塞原因：{goal['blocker']}")
    lines.extend(f"约束：{constraint}" for constraint in goal.get("constraints", []))
    evidence = goal.get("evidence", [])
    for index, criterion in enumerate(goal["acceptance"]):
        lines.append(f"验收 {index + 1}：{criterion}")
        if index < len(evidence) and evidence[index]:
            lines.append(f"  证据：{evidence[index]}")
    return "\n".join(lines)


def format_work_plan_for_terminal(items: Any, *, summary: Any = "", goal: dict[str, Any] | None = None) -> str:
    normalized_items = normalize_work_plan_items(items)
    normalized_summary = normalize_work_plan_summary(summary)
    if not normalized_items:
        return "当前没有工作计划。复杂任务开始后，AI 会在这里维护一个可见计划。"
    completed = sum(1 for item in normalized_items if item["status"] == "completed")
    lines = [f"当前工作计划：{completed}/{len(normalized_items)} 完成"]
    if goal:
        lines.append(format_work_goal(goal))
    if normalized_summary:
        lines.append(normalized_summary)
    for item in normalized_items:
        marker = {
            "pending": "[ ]",
            "in_progress": "[>]",
            "completed": "[x]",
        }[item["status"]]
        line = f"{marker} {item['title']}"
        if item.get("note"):
            line += f" - {item['note']}"
        lines.append(line)
    return "\n".join(lines)


def format_work_plan_for_context(items: Any, *, summary: Any = "", goal: dict[str, Any] | None = None) -> str:
    normalized_items = normalize_work_plan_items(items)
    if not normalized_items:
        return ""
    normalized_summary = normalize_work_plan_summary(summary)
    lines = ["当前可见工作计划（用户可见，不是隐藏推理）："]
    if goal:
        lines.append(format_work_goal(goal))
    if normalized_summary:
        lines.append(f"- summary: {normalized_summary}")
    for item in normalized_items:
        line = f"- [{item['status']}] {item['title']}"
        if item.get("note"):
            line += f" - {item['note']}"
        lines.append(line)
    return "\n".join(lines)


def _compact_text(value: Any, *, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."
