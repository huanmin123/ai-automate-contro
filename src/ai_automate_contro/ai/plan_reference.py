"""Ephemeral, model-only references. Executor tools always receive real paths."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from pathlib import Path
from secrets import token_hex
from stat import S_ISREG

from langchain_core.messages import AIMessage, ToolMessage

from ai_automate_contro.ai.run_turn import current_turn


ISSUERS = frozenset({
    "create_plan_package", "write_plan_package_file", "read_plan_package", "validate_plan",
    "review_plan_quality", "validate_debug_plan", "run_debug_plan",
})
TARGETS = frozenset({
    "validate_plan", "review_plan_quality", "run_plan", "read_plan_package",
    "read_latest_run_report", "list_output_artifacts", "read_output_artifact",
})


def _identity(path: Path):
    try:
        if not path.is_absolute() or path.name != "plan.json" or path.resolve(strict=True) != path:
            return None
        info = path.stat()
    except (OSError, ValueError, RuntimeError):
        return None
    if S_ISREG(info.st_mode):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    return None


@dataclass(frozen=True)
class PlanReference:
    thread: str
    path: str
    identity: tuple
    token: str

    def valid(self, terminal):
        return (self.thread == terminal.thread_id
                and self.path == terminal._runtime_context_state.get("current_plan_path")
                and self.identity == _identity(Path(self.path)))


def remember(terminal, request, message):
    turn = current_turn.get()
    name = request.tool_call["name"]
    if turn is None or name not in ISSUERS:
        return
    batch = next(m.tool_calls for m in reversed(request.state["messages"]) if isinstance(m, AIMessage))
    previous, turn.plan_reference = turn.plan_reference, None
    if len(batch) != 1 or not isinstance(message, ToolMessage) or message.status != "success":
        return
    result = json.loads(message.content)
    if result.get("ok") is not True:
        return
    if name == "read_plan_package":
        path = result["summary"]["path"]
    elif name == "run_debug_plan":
        path = result["result"]["plan_path"]
    else:
        path = result.get("plan_path")
    if not isinstance(path, str) or path != terminal._runtime_context_state.get("current_plan_path"):
        return
    identity = _identity(Path(path))
    if identity is not None:
        if previous and (previous.thread, previous.path, previous.identity) == (terminal.thread_id, path, identity):
            turn.plan_reference = previous
        else:
            turn.plan_reference = PlanReference(terminal.thread_id, path, identity, token_hex(4))


def offer(terminal, tools):
    turn = current_turn.get()
    reference = turn.plan_reference if turn is not None else None
    if reference is None:
        return tools, None
    if not reference.valid(terminal):
        turn.plan_reference = None
        return tools, None
    visible = set()
    view = []
    for tool in tools:
        if tool.name in TARGETS:
            schema = tool.tool_call_schema.model_json_schema()
            fields = schema["properties"]
            fields["plan_path"] = {
                "description": "当前入口优先用本次枚举中的短引用，单独调用。改写后重新查看枚举。其他计划传字符串路径。",
                "anyOf": [fields["plan_path"], {
                    "type": "object", "additionalProperties": False, "required": ["ref"],
                    "properties": {"ref": {"type": "string", "enum": [reference.token]}},
                }],
            }
            tool = tool.model_copy(update={"args_schema": schema})
            visible.add(tool.name)
        view.append(tool)
    return view, (reference, visible)


def guide(system, offered):
    if not offered or not offered[1]:
        return system
    reference, visible = offered
    example = json.dumps({"plan_path": {"ref": reference.token}}, separators=(",", ":"))
    hint = (
        f"当前入口参数示例 {example}\n"
        f"操作 current_plan_path 时，{', '.join(sorted(visible))} 优先直接用上例的 plan_path 对象，"
        "补齐其余参数，每次单独调用。它已绑定绝对路径。改写后引用可能已更新，重新读取本次示例，不要从历史调用复制 ref。"
        "其他入口、其他工具及 complete_on 仍传完整路径字符串。"
    )
    return system.model_copy(update={"content": system.content + "\n\n" + hint})


def _encoded_token(value):
    if isinstance(value, str):
        match = re.fullmatch(r'\s*\{\s*"ref"\s*:\s*"([0-9a-f]{8})"\s*\}\s*', value)
        if match:
            return match[1]
    return None


def encoded_reference(value):
    return _encoded_token(value) is not None


def expand(terminal, call, offered, *, single=True):
    value = call["args"].get("plan_path")
    turn = current_turn.get()
    token = _encoded_token(value)
    if token is not None:
        current = offered and call["name"] in offered[1]
        seen = turn is not None and (call["name"], token) in turn.shown_plan_refs
        if (current or seen) and not Path(value.strip()).exists():
            if current:
                raise ValueError("plan_path 收到了 JSON 字符串，本批未执行。核对目标后直接传本次枚举的短引用对象，"
                                 "不要加外层引号或转义；其他入口请传完整路径。")
            raise ValueError("plan_path 收到了过期引用的 JSON 字符串，本批未执行。当前工具未提供引用，"
                             "请核对目标后用实际完整路径重新提交尚需执行的调用。")
    if not isinstance(value, dict):
        return call
    if not single or not offered or turn is None:
        raise ValueError("计划短引用仅限当次展示该引用的工具单独调用。")
    reference, visible = offered
    if (call["name"] not in visible or value != {"ref": reference.token}
            or turn.plan_reference is not reference or not reference.valid(terminal)):
        raise ValueError("计划短引用无效或已过期。先核对目标，仅当它与 current_plan_path 一致且该工具当前提供引用时，按最新示例重新提交未执行的调用。否则请核实完整路径。")
    return dict(call, args=dict(call["args"], plan_path=reference.path))
