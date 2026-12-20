"""Feedback for an ordinary terminal turn. Never invoke a tool from this module."""
from __future__ import annotations

import json

from langchain_core.messages import AIMessage, ToolMessage
from pydantic import ValidationError

from ai_automate_contro.ai.terminal_tool_registry import AI_TERMINAL_TOOL_SPECS


MAX_CORRECTIONS = 2


def argument_errors(calls: list[dict]) -> dict[str, str]:
    errors = {}
    for call in calls:
        spec = AI_TERMINAL_TOOL_SPECS.get(call["name"])
        if spec is None:
            errors[call["id"]] = f"未知工具 {call['name']}，请检查工具列表或用 select_tool_groups 选择所需组。"
            continue
        try:
            spec.args_schema.model_validate(call["args"])
        except ValidationError as exc:
            errors[call["id"]] = str(exc)
    return errors


def rejected_batch(calls: list[dict], errors: dict[str, str], *, raw: bool = False) -> list[ToolMessage]:
    results = []
    for call in calls:
        call_id = call["id"]
        reason = errors.get(call_id, "同批其他调用参数无效，本调用未执行。")
        kind = "invalid_json" if raw else "invalid_arguments"
        if call_id not in errors:
            kind = "batch_rejected"
        elif call["name"] not in AI_TERMINAL_TOOL_SPECS:
            kind = "unknown_tool"
        payload = {
            "ok": False, "error": reason, "error_type": kind, "tool": call["name"],
            "executed": False, "retryable": True,
            "instruction": "本批均未执行。请按工具定义修正并重新提交尚需执行的调用。禁止重复已执行操作。",
        }
        if raw:
            payload["raw_arguments"] = call["arguments"]
        results.append(ToolMessage(
            tool_call_id=call_id, name=call["name"], status="error",
            content=json.dumps(payload, ensure_ascii=False),
        ))
    return results


def temporary_call(calls: list[dict]) -> AIMessage:
    # A provider may reject malformed arguments even in history. Only the paired
    # error messages carry the original text. This message never enters the graph.
    return AIMessage(content="", tool_calls=[
        {"name": c["name"], "id": c["id"], "args": {}} for c in calls
    ])
