"""Select model-facing tools without changing the executor's registry."""
from __future__ import annotations

import json

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from ai_automate_contro.ai.terminal_tool_registry import (
    AI_TERMINAL_TOOL_SPECS,
    DEFAULT_TOOL_GROUPS,
    model_tool_names,
    select_tool_groups,
)
from ai_automate_contro.ai.tool_schemas import SelectToolGroupsArgs


def model_tools_for_state(tools, state):
    by_name = {tool.name: tool for tool in tools}
    # A separately supplied tool set (e.g. isolated evaluation) owns its own catalog.
    if "select_tool_groups" not in by_name:
        return tools
    names = model_tool_names(state.get("active_tool_groups", DEFAULT_TOOL_GROUPS))
    return [by_name[name] for name in names if name in by_name]


def _error(call, reason: str) -> ToolMessage:
    return ToolMessage(name=call["name"], tool_call_id=call["id"], status="error",
                       content=json.dumps({"ok": False, "error": reason}, ensure_ascii=False))


def handle_group_call(request, handler, middleware, *, next_model_steps=None):
    """Return None for normal dispatch. All calls in a batch see its original state."""
    call, state = request.tool_call, request.state
    name = call["name"]
    if request.tool is None:
        return _error(call, "未知工具，请检查当前工具列表或用 select_tool_groups 选择所需组。")
    spec = AI_TERMINAL_TOOL_SPECS.get(name)
    if spec and spec.group in ("browser", "desktop") and spec.group not in state.get("active_tool_groups", ()):
        return _error(call, f"探测前先用 select_tool_groups 选择 {spec.group}，下一次请求生效。")
    if name != "select_tool_groups":
        return None
    batch = next(m.tool_calls for m in reversed(state["messages"]) if isinstance(m, AIMessage))
    if sum(item["name"] == name for item in batch) != 1:
        return _error(call, "同一批只能选择一次工具组。")
    try:
        # Preview the receipt before the tool announces success or updates the checkpoint.
        selection = select_tool_groups(groups=SelectToolGroupsArgs.model_validate(call["args"]).groups)
        receipt = ToolMessage(name=name, tool_call_id=call["id"],
                              content=json.dumps(selection, ensure_ascii=False, indent=2))
        system, tools = middleware.request_inputs({
            **state, "active_tool_groups": selection["groups"], "remaining_steps": next_model_steps,
        })
        messages = [*state["messages"], receipt]
        start = middleware.budget.cutoff(messages, 0)
        retained = middleware.history_view(messages[start:], tools)
        middleware.budget.estimate(system, tools, retained).check()
    except ValueError as error:
        return _error(call, str(error))
    message = handler(request)
    if not isinstance(message, ToolMessage) or message.status != "success":
        return message
    if json.loads(message.content) != selection:
        return message
    return Command(update={"messages": [message], "active_tool_groups": selection["groups"]})
