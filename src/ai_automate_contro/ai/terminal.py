from __future__ import annotations

import json
import sqlite3
import threading
import warnings
import re
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from ai_automate_contro.ai.session_compression import install_langgraph_warning_filter

install_langgraph_warning_filter()

from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware, wrap_model_call, wrap_tool_call
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

try:
    from langchain_core._api.deprecation import LangChainPendingDeprecationWarning

    warnings.filterwarnings("ignore", category=LangChainPendingDeprecationWarning)
except Exception:
    pass

from langgraph.checkpoint.sqlite import SqliteSaver

from ai_automate_contro.ai import plan_reference
from ai_automate_contro.ai.image_attachments import (
    ImageAttachment,
    build_human_message_additional_kwargs,
    build_human_message_content,
    expand_messages_image_attachments_for_model,
    image_attachment_placeholder,
)
from ai_automate_contro.ai.acceptance import AcceptanceStream, PlanAcceptance, load_acceptance
from ai_automate_contro.ai.langgraph_tools import build_langchain_tools
from ai_automate_contro.ai.file_search import assert_ripgrep_available
from ai_automate_contro.ai.session_store import current_ai_terminal_session
from ai_automate_contro.ai.terminal_approval import AITerminalApprovalMixin
from ai_automate_contro.ai.terminal_commands import AITerminalCommandsMixin
from ai_automate_contro.ai.verification import VerificationCancelled, VerificationMixin
from ai_automate_contro.ai.terminal_config import build_chat_model, load_ai_terminal_config
from ai_automate_contro.ai.terminal_events import AITerminalEvent, AITerminalEventSink
from ai_automate_contro.ai.session_compression import build_summarization_middleware, count_ai_terminal_tokens
from ai_automate_contro.ai.response_frames import observe_response
from ai_automate_contro.ai.run_recovery import RunBlocked, latest_for_source
from ai_automate_contro.ai.task_recovery import execution_hint
from ai_automate_contro.ai.run_turn import RECOVERY, StreamEnd, cancel_runs, current_turn, plan_call, protected_turn, source_for
from ai_automate_contro.ai.run_turn import RepairableArguments
from ai_automate_contro.ai.tool_repair import MAX_CORRECTIONS, argument_errors, rejected_batch, temporary_call
from ai_automate_contro.ai.tool_results import fold_tool_results
from ai_automate_contro.ai.tool_groups import handle_group_call, model_tools_for_state
from ai_automate_contro.ai.context_budget import ContextBudget, ContextWindowExceeded
from ai_automate_contro.ai.terminal_context import (
    AITerminalState,
    build_ai_terminal_context_middleware,
    context_system_message,
    merge_terminal_context,
)
from ai_automate_contro.ai.terminal_message_utils import (
    extract_interrupts,
    format_patch_approval_request,
    interrupt_action_requests,
    message_content_to_text,
)
from ai_automate_contro.ai.response_parsing import parse_json_response
from ai_automate_contro.ai.prompts.terminal import build_system_prompt
from ai_automate_contro.ai.terminal_state import AITerminalStateMixin
from ai_automate_contro.ai.terminal_tool_registry import PROTECTED_AI_TERMINAL_TOOLS
from ai_automate_contro.app.errors import format_error_for_terminal, is_external_ai_service_error


SLASH_COMMAND_RE = re.compile(r"^/([A-Za-z][A-Za-z0-9_-]*)(?:\s+(.*))?$")
BUSY_ALLOWED_COMMANDS = {"plan", "status"}
SESSION_TOOLS = {"update_work_plan", "select_tool_groups", "read_compression_archive"}
ASK_ONCE_CONFIRMATION_TIMEOUT_SECONDS = 1.5
SLASH_COMMANDS: dict[str, dict[str, str]] = {
    "approve": {"method": "do_approve", "description": "批准当前等待的受保护补丁操作"},
    "image": {"method": "do_image", "description": "把图片文件加入下一条消息"},
    "new": {"method": "do_new", "description": "新建一个会话"},
    "plan": {"method": "do_plan", "description": "查看当前 AI 工作计划"},
    "reject": {"method": "do_reject", "description": "拒绝当前等待审批的操作"},
    "resume": {"method": "do_resume", "description": "恢复已保存的会话"},
    "verify": {"method": "do_verify", "description": "起草并确认浏览器独立验收条件"},
    "sessions": {"method": "do_sessions", "description": "列出已保存会话"},
    "status": {"method": "do_status", "description": "查看当前线程、上下文、checkpoint 和待发送图片"},
}
IMAGE_PLACEHOLDER_RE = re.compile(r"\[(?:图片|Image) #(\d+)\]")


def _has_call_id(request, identifier):
    for messages in (request.state["messages"], request.messages):
        for message in messages:
            if isinstance(message, ToolMessage) and message.tool_call_id == identifier:
                return True
            if isinstance(message, AIMessage) and any(
                call["id"] == identifier for call in (*message.tool_calls, *message.invalid_tool_calls)
            ):
                return True
    return False


class AITerminal(
    AITerminalApprovalMixin,
    AITerminalCommandsMixin,
    VerificationMixin,
    AITerminalStateMixin,
):
    @property
    def graph_recursion_limit(self) -> int:
        if self._configured_graph_limit is not None:
            return self._configured_graph_limit
        return 128 if self._acceptance is not None else 160

    @graph_recursion_limit.setter
    def graph_recursion_limit(self, limit: int) -> None:
        self._configured_graph_limit = limit

    def __init__(self, project_root: Path, *, service: str = "default", thread_id: str = "default") -> None:
        self.project_root = project_root.resolve()
        assert_ripgrep_available()
        self.config = load_ai_terminal_config(self.project_root, service_name=service)
        self.model_name = str(self.config.service_config["model"])
        self.context_budget = ContextBudget.from_config(self.config.service_config)
        self._request_budgets: dict[str, dict[str, int]] = {}
        self._configured_graph_limit: int | None = None
        if "graph_recursion_limit" in self.config.service_config:
            self.graph_recursion_limit = int(self.config.service_config["graph_recursion_limit"])
        self.thread_id = thread_id
        self._current_turn_text: str | None = None
        self._current_turn_id: int = 0
        self._cancelled_turn_ids: set[int] = set()
        self._turn_lock = threading.Lock()
        self._ai_confirmation_lock = threading.Lock()
        self._ai_confirmation: AIConfirmationWait | None = None
        self._ask_once_mode = False
        self._acceptance: PlanAcceptance | None = None
        self._client_event_sink_local = threading.local()
        self._client_event_sink: AITerminalEventSink | None = None
        self._approval_resume_active = False
        self._last_error: str = ""
        self._pending_attachments: list[ImageAttachment] = []
        self._pending_attachment_placeholder_required: list[bool] = []
        self.checkpoint_path = self.project_root / ".keygen" / "ai-terminal-checkpoints.sqlite"
        self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_connection = sqlite3.connect(str(self.checkpoint_path), check_same_thread=False)
        self._model_clients = ExitStack()
        try:
            self._initialize_agent()
        except BaseException:
            self._close_checkpoint_connection()
            raise

    def _initialize_agent(self) -> None:
        self.checkpointer = SqliteSaver(self._checkpoint_connection)
        session_summary = current_ai_terminal_session(
            self.checkpointer,
            self.thread_id,
            project_root=self.project_root,
        )
        self._runtime_context_state = dict(session_summary.context_state) if session_summary is not None else {}
        self.tools = build_langchain_tools(
            self.project_root,
            latest_user_approved=self._latest_user_approved,
            before_tool_call=self._before_tool_call,
            after_tool_call=self._after_tool_call,
            thread_id_provider=lambda: self.thread_id,
            manual_confirmation_handler=lambda prompt: self._wait_for_ai_confirmation(prompt, wait_type="manual_confirm"),
            inspection_confirmation_handler=lambda prompt: self._wait_for_ai_confirmation(prompt, wait_type="post_run_inspection"),
            run_event_handler=self._handle_plan_run_event,
            quality_gate_provider=self._quality_context,
        )
        self.model = build_chat_model(
            self.config.service_config, service_name=self.config.service_name, clients=self._model_clients,
        )
        self.summary_middleware = build_summarization_middleware(
            self.model,
            project_root=self.project_root,
            thread_id_provider=lambda: self.thread_id,
        )
        self.summary_middleware.summary_request = self._model_request

        system_prompt = build_system_prompt()

        def system_for_state(state):
            merged = merge_terminal_context(state, self._runtime_context_state)
            system = context_system_message(system_prompt, merged)
            remaining = state.get("remaining_steps")
            if self._acceptance is None and remaining is not None and remaining * 4 <= self.graph_recursion_limit:
                system = system.model_copy(update={"content": system.content + (
                    "\n\n本轮图步数即将耗尽。停止重复检索，优先核对已有回执和必要产物。"
                    "已核实就按要求答复，缺证则报告缺口。不得重放操作，遵守停令、审批和未决核实要求。"
                )})
            if self._acceptance is None and merged.get("current_plan_path"):
                notice = self._run_notice(Path(merged["current_plan_path"]))
                if notice:
                    system = system.model_copy(update={"content": system.content + "\n\n" + notice})
            return system

        def request_inputs(state):
            if self._acceptance is not None:
                return self._acceptance.inputs(self.tools)
            tools, offered = plan_reference.offer(self, model_tools_for_state(self.tools, state))
            return plan_reference.guide(system_for_state(state), offered), tools

        def history_view(messages, tools):
            if any(getattr(tool, "name", None) == "read_compression_archive" for tool in tools):
                return fold_tool_results(messages, project_root=self.project_root, thread_id=self.thread_id)
            return messages

        self.summary_middleware.cancelled = self._execution_cancelled
        self.summary_middleware.budget = self.context_budget
        self.summary_middleware.request_inputs = request_inputs
        self.summary_middleware.history_view = history_view

        @wrap_model_call
        def prepare_model(request, handler):
            turn = current_turn.get()
            if self._execution_cancelled():
                return ModelResponse(result=[AIMessage(content="已停止本轮执行，请核实运行结果。")])
            acceptance = self._acceptance
            if acceptance is not None:
                system, tools = acceptance.inputs(request.tools)
                request = request.override(system_message=system, tools=tools)
            else:
                base_system = request.system_message
                tools, offered = plan_reference.offer(self, model_tools_for_state(request.tools, request.state))
                request = request.override(
                    system_message=plan_reference.guide(request.system_message, offered),
                    tools=tools, messages=history_view(request.messages, tools),
                )
            regenerating = None
            if acceptance is None and turn is not None and turn.pending_plan_check:
                self._check_plan_feedback(turn, request.state["messages"])
            while True:
                self._check_request_active()
                estimate = self.context_budget.estimate(request.system_message, request.tools, request.messages)
                estimate.check()
                self._request_budgets[self.thread_id] = estimate.snapshot()
                stream = AcceptanceStream() if acceptance is not None else (
                    StreamEnd(recovery_required=turn is not None and turn.started)
                )
                with self._model_request(stream):
                    response = handler(request)
                if acceptance is not None:
                    response = acceptance.guard_response(response, stream)
                    if turn is not None:
                        turn.final_stop = stream.finish == "stop"
                    return response
                if (stream.finish == "length" and turn is not None and not turn.started
                        and not turn.progress_regenerated and not getattr(self, "_resume_turn_id", None)):
                    progress = stream.single_progress(response)
                    allowed = [tool for tool in request.tools if tool.name == "update_work_plan"]
                    if progress and len(allowed) == 1:
                        turn.progress_regenerated = True
                        self._record_correction(
                            turn, "模型响应不完整。update_work_plan 因 length 截断，未执行。",
                            raw_calls=[progress],
                        )
                        regenerating = progress["id"]
                        offered = None
                        instruction = (
                            "上次 update_work_plan 因输出上限截断，未执行。仅用新调用 ID 单独提交一次"
                            "完整、简短的 update_work_plan，保留已核实的进度。不要续写旧参数或重复操作。"
                        )
                        request = request.override(tools=allowed, system_message=base_system.model_copy(
                            update={"content": base_system.content + "\n\n" + instruction}))
                        continue
                try:
                    stream.verify(response)
                except RepairableArguments as exc:
                    if turn is None or regenerating is not None:
                        raise
                    self._record_correction(turn, str(exc), raw_calls=exc.calls)
                    feedback = rejected_batch(exc.calls, exc.errors, raw=True)
                    request = request.override(messages=[*request.messages, temporary_call(exc.calls), *feedback])
                    continue
                if turn is None:
                    return response
                if regenerating is not None:
                    progress = stream.single_progress(response)
                    if not progress or progress["id"] == regenerating or _has_call_id(request, progress["id"]):
                        raise ValueError("工作计划重生成失败。必须用新 ID 单独调用 update_work_plan，未执行。")
                turn.final_stop = stream.finish == "stop"
                calls = response.result[-1].tool_calls
                turn.plan_offer = offered
                if offered:
                    reference, visible = offered
                    turn.shown_plan_refs.update((name, reference.token) for name in visible)
                remaining = request.state.get("remaining_steps")
                turn.next_model_steps = remaining - 4 if remaining is not None else None
                expanded = []
                errors = {}
                for call in calls:
                    try:
                        expanded.append(plan_reference.expand(self, call, offered, single=len(calls) == 1))
                    except ValueError as error:
                        errors[call["id"]] = str(error)
                errors.update(argument_errors(expanded))
                if not errors:
                    turn.pending_plan_check = any(c["name"] == "update_work_plan" for c in calls)
                    if not turn.pending_plan_check:
                        turn.argument_failures = 0
                    return self._guard_work_plan(response, request.state, turn)
                if regenerating is not None:
                    raise ValueError("工作计划重生成参数无效，未执行。" + "\n".join(errors.values()))
                self._record_correction(turn, "\n".join(errors.values()))
                feedback = rejected_batch(calls, errors)
                # HITL looks at the last assistant message even for calls that
                # already have matching results. Keep invalid approvals out of it.
                if any(c["name"] in PROTECTED_AI_TERMINAL_TOOLS for c in calls):
                    request = request.override(messages=[*request.messages, response.result[-1], *feedback])
                    continue
                return ModelResponse(result=[*response.result, *feedback])

        @wrap_tool_call
        def guard_plan_execution(request, handler):
            if self._acceptance is not None:
                with plan_call(request.tool_call, self.thread_id, self._execution_turn_id()):
                    return self._acceptance.dispatch(request, handler)
            turn = current_turn.get()
            call = plan_reference.expand(self, request.tool_call, turn.plan_offer if turn else None)
            if call is not request.tool_call:
                request = request.override(tool_call=call)
            result = handle_group_call(request, handler, self.summary_middleware,
                                       next_model_steps=turn.next_model_steps if turn else None)
            if result is not None:
                return result
            if request.tool_call["name"] == "update_work_plan":
                return self._call_work_plan_tool(request, handler)
            if request.tool_call["name"] in {"run_plan", "run_debug_plan", "propose_debug_fix"}:
                with plan_call(request.tool_call, self.thread_id, self._execution_turn_id()):
                    message = handler(request)
            else:
                message = handler(request)
            plan_reference.remember(self, request, message)
            if request.tool_call["name"] in {"validate_plan", "review_plan_quality", "run_plan"}:
                return self._advance_work_plan(request, message)
            return message

        self.graph = create_agent(
            model=self.model,
            tools=self.tools,
            system_prompt=system_prompt,
            state_schema=AITerminalState,
            middleware=[
                build_ai_terminal_context_middleware(system_for_state),
                inject_image_attachments_for_model,
                self.summary_middleware,
                prepare_model,
                guard_plan_execution,
                HumanInTheLoopMiddleware(
                    interrupt_on={
                        "apply_debug_patch_after_approval": {
                            "allowed_decisions": ["approve", "edit", "reject"],
                            "description": format_patch_approval_request,
                        }
                    }
                ),
            ],
            checkpointer=self.checkpointer,
        )

    def _record_correction(self, turn, error: str, **details) -> None:
        self._check_request_active()
        turn.argument_failures += 1
        if turn.argument_failures > MAX_CORRECTIONS:
            hint = RECOVERY if turn.started else ""
            self._emit_activity(
                "工具参数纠正失败", category="tool", phase="failed",
                source_kind="tool_argument_repair", error=error, **details,
            )
            raise ValueError(f"工具参数纠正 {MAX_CORRECTIONS} 次后仍失败。{error} {hint}")
        self._emit_activity(
            f"请模型纠正工具参数（{turn.argument_failures}/{MAX_CORRECTIONS}）",
            category="tool", phase="start", source_kind="tool_argument_repair", error=error, **details,
        )

    def _check_plan_feedback(self, turn, messages) -> None:
        turn.pending_plan_check = False
        for message in reversed(messages):
            if isinstance(message, AIMessage):
                break
            if isinstance(message, ToolMessage) and message.name == "update_work_plan":
                if message.status == "error" or json.loads(message.content).get("ok") is False:
                    self._record_correction(turn, message.content)
                    return
        turn.argument_failures = 0

    def _guard_work_plan(self, response: ModelResponse, state: AITerminalState, turn) -> ModelResponse:
        calls = [call for call in response.result[-1].tool_calls if call["name"] not in SESSION_TOOLS]
        turn.business_calls += len(calls)
        if not calls or turn.business_calls < 2:
            return response
        goal = state.get("work_plan_goal")
        if (goal and goal["status"] == "active" and state.get("work_plan_items")
                and state.get("work_plan_turn_id") == self._execution_turn_id()):
            return response

        # HITL inspects every call on the last AIMessage, even calls with a result.
        if any(call["name"] in PROTECTED_AI_TERMINAL_TOOLS for call in calls):
            raise ValueError("多步操作缺少本轮有效目标和工作计划，已在审批前停止，本批未执行。")

        # LangGraph dispatches only calls that have no matching ToolMessage.
        # Keep the original AIMessage so remaining session calls can run normally.
        error = json.dumps({
            "ok": False,
            "error": "此调用未执行。多步任务需要本轮已保存的 active 目标和工作计划。"
                     "请核对当前计划，必要时先调用 update_work_plan，再重新请求未执行的操作。不要重放已执行的操作。",
        }, ensure_ascii=False)
        rejected = [
            ToolMessage(name=call["name"], tool_call_id=call["id"], status="error", content=error)
            for call in calls
        ]
        return ModelResponse(result=[*response.result, *rejected], structured_response=response.structured_response)

    def _run_notice(self, entry: Path) -> str:
        try:
            entry = entry.resolve()
            record = latest_for_source(self.project_root, source_for(entry))
        except (OSError, sqlite3.Error, RunBlocked, ValueError, KeyError, TypeError) as exc:
            return f"无法确认当前计划的运行状态（{type(exc).__name__}: {exc}）。{RECOVERY}"
        if record is None:
            return ""
        if not record["pending"]:
            try:
                return execution_hint(entry, record)
            except Exception as exc:
                return f"无法复核历史执行证据（{type(exc).__name__}: {exc}），请重新核对现场。"
        run_id, status = record["run_id"], record["status"]
        turn = current_turn.get()
        if (status == "running" and turn is not None and turn.terminal is self and turn.started
                and record["thread_id"] == self.thread_id and record["turn_id"] == self._execution_turn_id()):
            return ""
        return f"当前计划未决运行 run_id={run_id} status={status}。{RECOVERY}"

    def _execution_turn_id(self) -> str:
        turn = self._request_turn_id if self._current_turn_text is not None else getattr(self, "_resume_turn_id", None)
        if not turn:
            raise RuntimeError("当前没有执行中的终端轮次。")
        return turn

    def _execution_cancelled(self):
        turn = current_turn.get()
        return self._verification_cancelled() or (turn is not None and turn.cancelled())

    @contextmanager
    def _model_request(self, stream=None):
        # The SDK can retry inside a single model invocation after a backoff.
        with observe_response(self.model.root_client, stream, before_attempt=self._check_request_active):
            self._check_request_active()
            yield

    def _check_request_active(self):
        if self._execution_cancelled():
            raise VerificationCancelled("本轮请求已取消。")

    def _emit_system_output(self, value: Any) -> None:
        self._emit_event(AITerminalEvent("system_output", text=str(value)))

    def _emit_error(self, msg: object, *, recovery_hint: str = "") -> None:
        text = self.format_error_message(msg, recovery_hint=recovery_hint)
        data = {}
        if recovery_hint:
            data["recovery_hint"] = recovery_hint
        self._last_error = text
        self._emit_activity("遇到错误，准备停止或等待处理", category="review", phase="failed", source_kind="error")
        self._emit_event(AITerminalEvent("error", text=text, data=data))

    def format_error_message(self, msg: object, *, recovery_hint: str = "") -> str:
        text = format_error_for_terminal(msg, project_root=self.project_root, suggest_fix=not recovery_hint)
        if isinstance(msg, BaseException) and is_external_ai_service_error(msg):
            text = self._format_ai_service_error(text)
        return f"{text}\n{recovery_hint}" if recovery_hint else text

    def _format_ai_service_error(self, text: str) -> str:
        service = getattr(self.config, "service_name", "default")
        service_config = getattr(self.config, "service_config", {})
        model = service_config.get("model", self.model_name) if isinstance(service_config, dict) else self.model_name
        base_url = service_config.get("base_url", "") if isinstance(service_config, dict) else ""
        api_key = service_config.get("api_key", "") if isinstance(service_config, dict) else ""
        api_key_env = service_config.get("api_key_env", "") if isinstance(service_config, dict) else ""
        lines = [text, "", "AI service:"]
        lines.append(f"  service={service}")
        lines.append(f"  model={model}")
        if base_url:
            lines.append(f"  base_url={base_url}")
        if api_key:
            lines.append(f"  api_key={api_key}")
        if api_key_env:
            lines.append(f"  api_key_env={api_key_env}")
        lines.extend(
            [
                "",
                "这表示请求已经发到配置的 OpenAI-compatible 服务，但服务返回了错误或超时。",
                "项目不会自动降级、换模型或改协议；请检查服务额度、模型名、base_url、网络和服务状态。",
            ]
        )
        return "\n".join(lines)

    @contextmanager
    def client_event_sink(self, sink: AITerminalEventSink) -> Iterator[None]:
        local = getattr(self, "_client_event_sink_local", None)
        if local is None:
            local = threading.local()
            self._client_event_sink_local = local
        previous_sink = getattr(local, "sink", None)
        previous_fallback_sink = getattr(self, "_client_event_sink", None)
        local.sink = sink
        self._client_event_sink = sink
        try:
            yield
        finally:
            if previous_sink is None:
                try:
                    del local.sink
                except AttributeError:
                    pass
            else:
                local.sink = previous_sink
            self._client_event_sink = previous_fallback_sink

    @protected_turn
    def run_event_turn(
        self, line: str, sink: AITerminalEventSink, *, verification_stop: threading.Event | None = None,
        turn_stop: threading.Event | None = None,
    ) -> bool:
        """Run one UI client turn and emit structured events to the supplied sink."""
        if turn_stop is not None and turn_stop.is_set():
            return False
        lifetime = nullcontext()
        if verification_stop is not None or str(line).lower().startswith("/verify"):
            lifetime = self._verification_lifetime(verification_stop or current_turn.get().stop)
        with lifetime, self.client_event_sink(sink):
            self.emit_client_status_snapshot()
            self._emit_activity("开始处理用户请求", category="thinking", phase="start", source_kind="turn")
            should_exit = self.handle_input(line)
            if should_exit:
                self._emit_event(AITerminalEvent("exit_requested", text="已收到退出命令。"))
            self._emit_activity("本轮事件处理完成", category="review", phase="done", source_kind="turn")
            self.emit_client_status_snapshot()
            return bool(should_exit)

    def client_status_snapshot(self) -> dict[str, Any]:
        """Return a small UI-safe status snapshot for agent clients."""
        try:
            estimated_tokens = count_ai_terminal_tokens(self._current_messages())
        except Exception:
            estimated_tokens = None
        try:
            current_interrupts = self._current_interrupts()
            current_confirmation = self._current_ai_confirmation()
            pending_approval = bool(current_interrupts) or current_confirmation is not None
            pending_approval_kind = "tool_approval" if current_interrupts else ("active_wait" if current_confirmation is not None else "")
            active_wait = (
                {"wait_type": current_confirmation.wait_type, "prompt": current_confirmation.prompt}
                if current_confirmation is not None
                else {}
            )
        except Exception:
            pending_approval = False
            pending_approval_kind = ""
            active_wait = {}
        return {
            "project_root": str(self.project_root),
            "service": self.config.service_name,
            "model": self.model_name,
            "thread_id": self.thread_id,
            "busy": self._is_agent_busy(),
            "estimated_tokens": estimated_tokens,
            "context_window": self._context_window_status(estimated_tokens),
            "pending_approval": pending_approval,
            "pending_approval_kind": pending_approval_kind,
            "active_wait": active_wait,
            "pending_attachments": len(self._pending_attachments),
            "pending_image_files": [item.to_dict() for item in self._pending_attachments],
            "context_state": self._context_state(),
            "last_error": self._last_error,
        }

    def emit_client_status_snapshot(self) -> None:
        self._emit_event(AITerminalEvent("context_updated", data=self.client_status_snapshot()))

    def _emit_event(self, event: AITerminalEvent) -> bool:
        local = getattr(self, "_client_event_sink_local", None)
        sink = getattr(local, "sink", None) if local is not None else None
        if sink is None:
            sink = getattr(self, "_client_event_sink", None)
        if sink is None:
            return False
        sink(event)
        return True

    def handle_input(self, line: str) -> bool:
        raw_text = str(line)
        if not raw_text.strip():
            return False
        if raw_text.strip().split(maxsplit=1)[0].lower() == "/verify":
            self.do_verify(raw_text)
            return False
        if getattr(self, "_proposal", None) is not None and not raw_text.startswith("/"):
            self._proposal = None
            self._emit_system_output("验收草案已失效。这条消息未发送给模型，请重新发送。")
            return False
        self._proposal = None
        text = raw_text.rstrip()
        handle_confirmation = getattr(self, "_handle_ai_confirmation_reply", None)
        if callable(handle_confirmation) and handle_confirmation(text):
            return False
        parsed_command = _parse_slash_command(text)
        if parsed_command is None:
            if text.startswith("/"):
                self._emit_error("AI 命令格式：必须写在行首，格式为 /command 或 /command <args>，命令名必须以英文字母开头。")
                return False
            if self._is_agent_busy():
                self._emit_error("AI 正在处理上一轮请求；请等待当前回复完成。")
                return False
            self.handle_user_request(text)
            return False
        command, arg = parsed_command
        normalized = command.lower()
        if self._is_agent_busy() and normalized not in BUSY_ALLOWED_COMMANDS:
            self._emit_error("AI 正在处理上一轮请求；请等待当前回复完成。")
            return False
        command_spec = SLASH_COMMANDS.get(normalized)
        method_name = command_spec["method"] if command_spec else None
        if method_name:
            method = getattr(self, method_name)
            method(arg)
            return False
        self.handle_user_request(text)
        return False

    def handle_user_request(self, line: str) -> None:
        raw_text = str(getattr(line, "command_and_args", str(line)))
        if not raw_text.strip():
            return
        text = raw_text.rstrip()
        if text.startswith("/") and self._handle_slash_command(text):
            return
        if self._current_interrupts():
            self._emit_error("当前有补丁审批等待处理；请先输入 /approve 或 /reject <原因>。")
            return
        self._run_agent_turn(text)

    def _wait_for_ai_confirmation(self, prompt: str, *, wait_type: str) -> bool:
        interactive = getattr(self, "_verification_cancel", None)
        if interactive is None and getattr(self, "_acceptance", None) is not None:
            self._acceptance.blocked = f"等待人工确认 {wait_type}"
        wait = AIConfirmationWait(prompt=str(prompt), wait_type=wait_type)
        if turn := current_turn.get():
            wait.stop = turn.stop
        with self._ai_confirmation_lock:
            if self._execution_cancelled():
                return False
            if self._ai_confirmation is not None:
                raise RuntimeError("AI 模式已有一个等待确认的 plan。")
            self._ai_confirmation = wait
        self._emit_activity("等待用户确认", category="run", phase="start", source_kind="approval_requested")
        self._emit_event(
            AITerminalEvent(
                "approval_requested",
                text=(_format_ai_confirmation_prompt(wait) if interactive is None else
                      f"{wait.prompt}\n请在同一浏览器中操作后回复“继续”，或回复“停止”。"),
                data={"approval_kind": "active_wait", "wait_type": wait_type, "wait_prompt": wait.prompt},
            )
        )
        if self._ask_once_mode:
            wait.event.wait(timeout=ASK_ONCE_CONFIRMATION_TIMEOUT_SECONDS)
            if not wait.event.is_set():
                wait.accepted = False
                if turn := current_turn.get():
                    turn.stop.set()
                with self._ai_confirmation_lock:
                    if self._ai_confirmation is wait:
                        self._ai_confirmation = None
                raise RuntimeError(
                    "当前 AI 请求已经启动需要人工确认的可见 Playwright 浏览器流程。"
                    "脚本化 ai ask 不会等待人工操作，也不能在进程结束后保留可继续接管的浏览器。"
                    "请在 Textual 客户端里重新发起这类需要人工介入的任务，"
                    "并在同一个正在运行的客户端和 Playwright 浏览器窗口中完成操作后回复“继续”。"
                )
        wait.event.wait()
        with self._ai_confirmation_lock:
            if self._ai_confirmation is wait:
                self._ai_confirmation = None
        if not wait.accepted and (turn := current_turn.get()):
            turn.stop.set()
        if interactive is not None and not wait.accepted:
            self._acceptance.blocked = f"人工确认未通过 {wait_type}"
        return bool(wait.accepted)

    def _handle_ai_confirmation_reply(self, text: str) -> bool:
        if self._current_ai_confirmation() is None:
            return False
        handled = self.submit_ai_confirmation_reply(text)
        if not handled:
            self._emit_system_output("确认：这句话不是明确的继续或停止，已保留给主 agent 作为反馈处理。")
        return True

    def submit_ai_confirmation_reply(self, text: str) -> bool:
        wait = self._current_ai_confirmation()
        if wait is None:
            return False
        if getattr(self, "_verification_cancel", None) is not None:
            decision = classify_ai_confirmation_reply(text)
            with self._ai_confirmation_lock:
                if wait is not self._ai_confirmation or wait.event.is_set() or decision == "unclear":
                    return False
                wait.accepted = decision == "approve"
                if not wait.accepted:
                    self._verification_cancel.set()
                wait.event.set()
            self._emit_system_output("确认：已理解为继续。" if wait.accepted else "确认：已理解为停止。")
            return True
        decision = self._classify_ai_confirmation_reply(text, wait)
        with self._ai_confirmation_lock:
            if wait is not self._ai_confirmation or wait.event.is_set() or decision not in ("approve", "reject"):
                return False
            wait.accepted = decision == "approve"
            if not wait.accepted and wait.stop is not None:
                wait.stop.set()
            wait.event.set()
        self._emit_system_output("确认：已理解为继续。" if wait.accepted else "确认：已理解为停止。")
        return True

    def _classify_ai_confirmation_reply(self, text: str, wait: "AIConfirmationWait") -> str:
        return self.classify_wait_confirmation_reply(text, prompt=wait.prompt, wait_type=wait.wait_type)

    def classify_wait_confirmation_reply(
        self,
        text: str,
        *,
        prompt: str = "",
        wait_type: str = "",
        context: dict[str, Any] | None = None,
    ) -> str:
        classifier_context = self._wait_classifier_context(prompt=prompt, wait_type=wait_type, client_context=context)
        deterministic_decision = _deterministic_wait_decision(
            text,
            allow_natural_completion=True,
            prompt=prompt,
            wait_type=wait_type,
            context=classifier_context,
        )
        if deterministic_decision is not None:
            return deterministic_decision
        try:
            messages = [
                (
                    "system",
                    "你是 agent CLI 的等待判定器。只判断用户这句话是在继续当前等待、停止当前等待，还是反馈/纠正任务；不能执行任务，不能解释。"
                    "只返回 JSON：{\"decision\":\"approve|reject|unclear\"}。"
                    "approve 表示用户明确要继续，或结合上下文可判断当前等待要求的人工操作、检查、弹窗处理、输入、选择、确认等已经完成。"
                    "reject 表示用户明确停止、取消或终止当前等待。"
                    "unclear 表示提问、补充、纠正、报错、部分完成、或虽然说继续但同时指出问题；不确定就选 unclear。"
                    "必须结合等待上下文判断用户行为意图，不要依赖固定场景或字面关键词。",
                ),
                (
                    "user",
                    "等待上下文：\n"
                    f"{_format_classifier_context(classifier_context)}\n\n"
                    f"用户回复：{text}",
                ),
            ]
            self.context_budget.check_payload(messages)
            response = self.model.invoke(messages)
            if getattr(response, "response_metadata", {}).get("finish_reason") in ("length", "content_filter"):
                return "unclear"
            raw = message_content_to_text(getattr(response, "content", response))
            parsed = parse_json_response(raw)
            decision = str(parsed.get("decision", "")).strip().lower()
            if decision in {"approve", "reject", "unclear"}:
                return decision
        except ContextWindowExceeded:
            raise
        except Exception:
            pass
        deterministic_decision = _deterministic_wait_decision(
            text,
            allow_natural_completion=True,
            prompt=prompt,
            wait_type=wait_type,
            context=classifier_context,
        )
        if deterministic_decision is not None:
            return deterministic_decision
        explicit_decision = classify_ai_confirmation_reply(text)
        if explicit_decision in {"approve", "reject"}:
            return explicit_decision
        return "unclear"

    def classify_active_turn_input(
        self,
        text: str,
        *,
        prompt: str = "",
        wait_type: str = "",
        context: dict[str, Any] | None = None,
    ) -> str:
        wait = self._current_ai_confirmation()
        if wait is not None:
            if getattr(self, "_verification_cancel", None) is not None:
                # Route ambiguous input back to the same wait. Only the local parser may resolve it.
                return "confirm_current_wait"
            prompt = wait.prompt
            wait_type = wait.wait_type
        classifier_context = self._wait_classifier_context(prompt=prompt, wait_type=wait_type, client_context=context)
        deterministic_decision = _deterministic_wait_decision(
            text,
            allow_natural_completion=True,
            prompt=prompt,
            wait_type=wait_type,
            context=classifier_context,
        )
        if deterministic_decision in {"approve", "reject"}:
            return "confirm_current_wait"
        if deterministic_decision == "unclear":
            return "feedback_or_correction"
        try:
            messages = [
                (
                    "system",
                    "你是 agent CLI 的输入意图判定器。只判断用户这句话是在确认当前等待，还是在反馈/纠正任务；不能执行任务，不能解释。"
                    "只返回 JSON：{\"intent\":\"confirm_current_wait|feedback_or_correction\"}。"
                    "confirm_current_wait 用于明确继续/停止控制，或结合上下文可判断当前等待要求的人工操作、检查、弹窗处理、输入、选择、确认等已经完成。"
                    "feedback_or_correction 用于提问、补充、纠正、报错、部分完成，或虽然说继续但同时指出问题。"
                    "必须结合等待上下文判断用户行为意图，不要依赖固定场景或字面关键词；不确定就选 feedback_or_correction。",
                ),
                (
                    "user",
                    "等待上下文：\n"
                    f"{_format_classifier_context(classifier_context)}\n\n"
                    f"用户输入：{text}",
                ),
            ]
            self.context_budget.check_payload(messages)
            response = self.model.invoke(messages)
            if getattr(response, "response_metadata", {}).get("finish_reason") in ("length", "content_filter"):
                return "feedback_or_correction"
            raw = message_content_to_text(getattr(response, "content", response))
            parsed = parse_json_response(raw)
            intent = str(parsed.get("intent", "")).strip().lower()
            if intent in {"confirm_current_wait", "feedback_or_correction"}:
                return intent
        except ContextWindowExceeded:
            raise
        except Exception:
            pass
        deterministic_decision = _deterministic_wait_decision(
            text,
            allow_natural_completion=True,
            prompt=prompt,
            wait_type=wait_type,
            context=classifier_context,
        )
        if deterministic_decision in {"approve", "reject"}:
            return "confirm_current_wait"
        if classify_ai_confirmation_reply(text) in {"approve", "reject"}:
            return "confirm_current_wait"
        return "feedback_or_correction"

    def _wait_classifier_context(
        self,
        *,
        prompt: str = "",
        wait_type: str = "",
        client_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        active_wait: dict[str, Any] = {"wait_type": wait_type, "prompt": prompt}
        try:
            wait = self._current_ai_confirmation()
        except Exception:
            wait = None
        if wait is not None:
            active_wait = {"wait_type": wait.wait_type, "prompt": wait.prompt}
        try:
            context_state = self._context_state()
        except Exception:
            context_state = {}
        return _sanitize_classifier_context(
            {
                "active_wait": active_wait,
                "terminal_context": context_state,
                "client_context": client_context or {},
            }
        )

    def _current_ai_confirmation(self) -> "AIConfirmationWait | None":
        lock = getattr(self, "_ai_confirmation_lock", None)
        if lock is None:
            return None
        with lock:
            return self._ai_confirmation

    def _handle_slash_command(self, text: str) -> bool:
        parsed_command = _parse_slash_command(text)
        if parsed_command is None:
            if str(text).startswith("/"):
                self._emit_error("AI 命令格式：必须写在行首，格式为 /command 或 /command <args>，命令名必须以英文字母开头。")
                return True
            return False
        command, arg = parsed_command
        normalized = command.lower()
        command_spec = SLASH_COMMANDS.get(normalized)
        method_name = command_spec["method"] if command_spec else None
        if method_name:
            if self._is_agent_busy() and normalized not in BUSY_ALLOWED_COMMANDS:
                self._emit_error("AI 正在处理上一轮请求；请等待当前回复完成。")
                return True
            getattr(self, method_name)(text if normalized == "verify" else arg)
            return True
        self._emit_error(f"未知 AI 会话命令：/{command}")
        return True

    @protected_turn
    def _run_agent_turn(self, text: str) -> None:
        turn_id = self._begin_agent_turn(text)
        if turn_id is None:
            self._emit_error("AI 正在处理上一轮请求；请等待当前回复完成。")
            return
        try:
            text, attachments = self._prepare_input_attachments(text)
            self._set_agent_turn_text(turn_id, text)
        except Exception as error:
            self._finish_agent_turn(turn_id, error=str(error))
            self._emit_error(error)
            return
        self._emit_user_message(text)
        try:
            final_state, streamed = self._invoke_agent_text_streaming(text, attachments, turn_id=turn_id)
        except KeyboardInterrupt:
            self._finish_agent_turn(turn_id, error="AI 回复已被用户中断。")
            self._emit_error("AI 回复已被用户中断。")
            return
        except Exception as error:
            self._finish_agent_turn(turn_id, error=str(error))
            self._sync_current_session_index()
            self._emit_error(error, recovery_hint=current_turn.get().recovery_hint())
            return

        if not self._finish_agent_turn(turn_id):
            return
        if attachments:
            self._clear_pending_attachments()
        self._last_error = ""
        self._sync_current_session_index()
        if self._print_pending_interrupt(final_state):
            return
        current_turn.get().finished = True
        if streamed:
            return
        messages = list(final_state.get("messages", []))
        last_message = self._last_assistant_message(messages)
        if last_message:
            self._emit_assistant_message(last_message)

    def _quality_context(self):
        case = self._acceptance
        if case is not None and case.quality_context is not None:
            return dict(case.quality_context)
        return self._context_state()

    @protected_turn
    def ask_once(
        self, text: str, event_sink: AITerminalEventSink | None = None, *, acceptance_file: str | Path | None = None,
    ) -> dict[str, Any]:
        """发送一条消息并等待 LangGraph agent 完成。"""
        normalized = text.strip()
        if not normalized:
            raise ValueError("ai ask 需要一条非空消息。")
        turn_id = self._begin_agent_turn(normalized)
        if turn_id is None:
            raise RuntimeError("AI 正在处理上一轮请求；请等待当前轮次结束后再使用 ai ask。")
        self._proposal = None
        if self._current_interrupts():
            self._finish_agent_turn(turn_id)
            raise RuntimeError("AI 会话有等待审批的操作；请进入 Textual 客户端后输入 /approve 或 /reject。")

        previous_ask_once_mode = bool(getattr(self, "_ask_once_mode", False))
        self._ask_once_mode = True
        attachments: list[ImageAttachment] = []
        with self.client_event_sink(event_sink) if event_sink is not None else _null_event_sink():
            self.emit_client_status_snapshot()
            self._emit_activity("开始处理脚本化 AI 请求", category="thinking", phase="start", source_kind="turn")
            try:
                normalized, attachments = self._prepare_input_attachments(normalized)
                self._set_agent_turn_text(turn_id, normalized)
                acceptance = (load_acceptance(Path(acceptance_file), normalized, self.thread_id, self._request_turn_id)
                              if acceptance_file is not None else None)
                self._acceptance = acceptance
                final_state = self._invoke_agent_text(normalized, attachments)
            except Exception as error:
                self._finish_agent_turn(turn_id, error=str(error))
                self._last_error = str(error)
                self._sync_current_session_index()
                hint = current_turn.get().recovery_hint() if acceptance_file is None else ""
                self._emit_error(error, recovery_hint=hint)
                self.emit_client_status_snapshot()
                raise
            finally:
                self._acceptance = None
                self._ask_once_mode = previous_ask_once_mode

            if not self._finish_agent_turn(turn_id):
                self.emit_client_status_snapshot()
                raise RuntimeError("AI 请求已被取消。")

        if attachments:
            self._clear_pending_attachments()
        self._last_error = ""
        self._sync_current_session_index()
        with self.client_event_sink(event_sink) if event_sink is not None else _null_event_sink():
            self.emit_client_status_snapshot()

        messages = list(final_state.get("messages", []))
        interrupts = extract_interrupts(final_state) or self._current_interrupts()
        summary = acceptance.finish(bool(interrupts)) if acceptance is not None else None
        current_turn.get().finished = not interrupts and (
            summary is None or summary["verdict"] in {"passed", "product_defect"}
        )
        return {
            "ok": True,
            "thread_id": self.thread_id,
            "model": self.model_name,
            "pending_approval": bool(interrupts),
            "approval_requests": interrupt_action_requests(interrupts),
            **({"acceptance": summary} if summary is not None else {}),
            "assistant_message": "" if interrupts else self._last_assistant_message(messages),
            "messages": len(messages),
            "checkpoint_path": str(self.checkpoint_path),
            "context_state": self._context_state(),
        }

    def _invoke_agent_text(self, text: str, attachments: list[ImageAttachment]) -> dict[str, Any]:
        message = HumanMessage(
            content=build_human_message_content(text, attachments),
            additional_kwargs=build_human_message_additional_kwargs(attachments),
        )
        previous_running = getattr(self, "_graph_running", False)
        self._graph_running = True
        try:
            result = self.graph.invoke(
                {"messages": [message]},
                config=self._graph_config(),
            )
        except BaseException:
            self._discard_pending_context_state(self.thread_id)
            raise
        finally:
            self._graph_running = previous_running
            self._clear_work_plan_overlay()
        self._flush_pending_context_state(self.thread_id)
        return result

    def _invoke_agent_text_streaming(
        self,
        text: str,
        attachments: list[ImageAttachment],
        *,
        turn_id: int,
    ) -> tuple[dict[str, Any], bool]:
        message = HumanMessage(
            content=build_human_message_content(text, attachments),
            additional_kwargs=build_human_message_additional_kwargs(attachments),
        )
        return self._invoke_graph_streaming({"messages": [message]}, turn_id=turn_id)

    def _invoke_graph_streaming(self, graph_input: Any, *, turn_id: int | None = None) -> tuple[dict[str, Any], bool]:
        final_state: dict[str, Any] | None = None
        streamed = False
        suppress_stream_output = False
        cancelled = False
        indicator = self._start_thinking_indicator()
        previous_running = getattr(self, "_graph_running", False)
        self._graph_running = True
        try:
            for event in self.graph.stream(
                graph_input,
                config=self._graph_config(),
                stream_mode=["messages", "values"],
            ):
                if self._stream_turn_cancelled(turn_id):
                    suppress_stream_output = True
                    if turn_id is not None:
                        cancelled = True
                        break
                mode, payload = _split_stream_event(event)
                if mode == "values" and isinstance(payload, dict):
                    final_state = payload
                    continue
                if mode != "messages":
                    continue
                if suppress_stream_output:
                    if indicator is not None:
                        self._stop_thinking_indicator(indicator)
                        indicator = None
                    continue
                chunk_text = _stream_message_text(payload)
                if not chunk_text:
                    continue
                if not streamed:
                    self._stop_thinking_indicator(indicator)
                    indicator = None
                    streamed = True
                self._stream_response_text(chunk_text)
        except BaseException:
            self._discard_pending_context_state(self.thread_id)
            raise
        finally:
            self._graph_running = previous_running
            self._clear_work_plan_overlay()
            if indicator is not None:
                self._stop_thinking_indicator(indicator)
        if streamed and not suppress_stream_output:
            self._stream_response_newline()
        if final_state is None:
            state = self.graph.get_state(self._graph_config())
            values = getattr(state, "values", {})
            final_state = values if isinstance(values, dict) else {}
        if cancelled:
            self._discard_pending_context_state(self.thread_id)
        else:
            self._flush_pending_context_state(self.thread_id)
        return final_state, streamed

    def _prepare_input_attachments(self, text: str) -> tuple[str, list[ImageAttachment]]:
        text, attachments, required = reconcile_pending_image_attachments(
            text,
            self._pending_attachments,
            self._pending_attachment_placeholder_required,
            preserve_when_absent=False,
        )
        self._pending_attachments = attachments
        self._pending_attachment_placeholder_required = required
        return text, list(attachments)

    def _clear_pending_attachments(self) -> None:
        self._pending_attachments.clear()
        self._pending_attachment_placeholder_required.clear()

    def _emit_user_message(self, text: str) -> None:
        return

    def _emit_assistant_message(self, text: str) -> None:
        if self._emit_event(AITerminalEvent("assistant_delta", text=str(text))):
            self._emit_event(AITerminalEvent("assistant_done"))

    def close(self) -> None:
        self._discard_pending_context_state()
        if getattr(self, "_verification_scope", None) is not None and self.cancel_verification(closing=True):
            return
        if cancel_runs(self, closing=True):
            return
        wait: AIConfirmationWait | None = None
        lock = getattr(self, "_ai_confirmation_lock", None)
        if lock is not None:
            with lock:
                wait = self._ai_confirmation
                self._ai_confirmation = None
        if wait is not None and not wait.event.is_set():
            wait.accepted = False
            wait.event.set()
        self._close_checkpoint_connection()

    def _begin_agent_turn(self, text: str) -> int | None:
        lock = self._ensure_turn_lock()
        with lock:
            if getattr(self, "_current_turn_text", None) is not None:
                return None
            current_turn_id = int(getattr(self, "_current_turn_id", 0) or 0) + 1
            self._current_turn_id = current_turn_id
            self._request_turn_id = uuid4().hex
            if not isinstance(getattr(self, "_cancelled_turn_ids", None), set):
                self._cancelled_turn_ids = set()
            self._current_turn_text = str(text)
            return current_turn_id

    def _set_agent_turn_text(self, turn_id: int, text: str) -> None:
        lock = self._ensure_turn_lock()
        with lock:
            if getattr(self, "_current_turn_id", 0) == turn_id and getattr(self, "_current_turn_text", None) is not None:
                self._current_turn_text = str(text)

    def _finish_agent_turn(self, turn_id: int, *, error: str = "") -> bool:
        lock = self._ensure_turn_lock()
        with lock:
            cancelled_turn_ids = getattr(self, "_cancelled_turn_ids", set())
            if turn_id in cancelled_turn_ids:
                cancelled_turn_ids.discard(turn_id)
                if getattr(self, "_current_turn_id", 0) == turn_id:
                    self._current_turn_text = None
                return False
            if getattr(self, "_current_turn_id", 0) == turn_id:
                self._current_turn_text = None
            if error:
                self._last_error = error
        return True

    def _is_agent_busy(self) -> bool:
        lock = self._ensure_turn_lock()
        with lock:
            return getattr(self, "_current_turn_text", None) is not None

    def _cancel_agent_turn(self) -> bool:
        active = cancel_runs(self)
        lock = self._ensure_turn_lock()
        with lock:
            if getattr(self, "_current_turn_text", None) is None:
                return active
            if not isinstance(getattr(self, "_cancelled_turn_ids", None), set):
                self._cancelled_turn_ids = set()
            if getattr(self, "_verification_cancel", None) is not None:
                self.cancel_verification()
            self._cancelled_turn_ids.add(self._current_turn_id)
            self._current_turn_text = None
        return True

    def _current_agent_turn_cancelled(self) -> bool:
        return self._agent_turn_cancelled(None)

    def _stream_turn_cancelled(self, turn_id: int | None) -> bool:
        if turn_id is None:
            checker = getattr(self, "_current_agent_turn_cancelled", None)
            if callable(checker):
                return bool(checker())
        return self._agent_turn_cancelled(turn_id)

    def _agent_turn_cancelled(self, turn_id: int | None) -> bool:
        lock = self._ensure_turn_lock()
        with lock:
            target_turn_id = getattr(self, "_current_turn_id", 0) if turn_id is None else turn_id
            cancelled_turn_ids = getattr(self, "_cancelled_turn_ids", set())
            return target_turn_id in cancelled_turn_ids

    def _ensure_turn_lock(self) -> threading.Lock:
        lock = getattr(self, "_turn_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._turn_lock = lock
        if not hasattr(self, "_current_turn_text"):
            self._current_turn_text = None
        if not hasattr(self, "_current_turn_id"):
            self._current_turn_id = 0
        if not isinstance(getattr(self, "_cancelled_turn_ids", None), set):
            self._cancelled_turn_ids = set()
        return lock

    def _command_allowed_while_busy(self, line: str) -> bool:
        text = str(line).rstrip()
        if not text:
            return True
        parsed_command = _parse_slash_command(text)
        if parsed_command is None:
            return False
        command = parsed_command[0].lower()
        return command in BUSY_ALLOWED_COMMANDS

    def can_handle_input_during_turn(self, line: str) -> bool:
        if self._current_ai_confirmation() is not None:
            return True
        return self._command_allowed_while_busy(line)

    def _stream_response_text(self, text: str) -> None:
        self._emit_event(AITerminalEvent("assistant_delta", text=str(text)))

    def _stream_response_newline(self) -> None:
        self._emit_event(AITerminalEvent("assistant_done"))

    def _start_thinking_indicator(self) -> Any:
        self._emit_event(AITerminalEvent("status", text="正在思考"))
        return None

    def _stop_thinking_indicator(self, indicator: Any) -> None:
        if indicator is not None:
            indicator.stop()


def check_ai_terminal_service(
    project_root: Path,
    *,
    service: str = "default",
    thread_id: str = "ai-check",
    message: str = "只回复 ok",
) -> dict[str, Any]:
    """Send one real AI request through the same terminal path used by the Textual client."""
    terminal: AITerminal | None = None
    try:
        terminal = AITerminal(project_root, service=service, thread_id=thread_id)
        result = terminal.ask_once(message)
        return {
            "ok": True,
            "check": "ai_terminal_service",
            "service": terminal.config.service_name,
            "model": terminal.model_name,
            "thread_id": terminal.thread_id,
            "assistant_message": result.get("assistant_message", ""),
            "pending_approval": bool(result.get("pending_approval")),
            "checkpoint_path": result.get("checkpoint_path", ""),
            "context_state": result.get("context_state", {}),
        }
    except Exception as error:
        if terminal is not None:
            formatted_error = terminal.format_error_message(error)
            model = terminal.model_name
            resolved_service = terminal.config.service_name
            service_config = terminal.config.service_config
        else:
            formatted_error = format_error_for_terminal(error, project_root=project_root)
            model = ""
            resolved_service = service
            service_config = {}
        base_url = service_config.get("base_url", "") if isinstance(service_config, dict) else ""
        return {
            "ok": False,
            "check": "ai_terminal_service",
            "service": resolved_service,
            "model": model,
            "base_url": base_url,
            "thread_id": thread_id,
            "error_type": type(error).__name__,
            "error": str(error),
            "formatted_error": formatted_error,
        }
    finally:
        if terminal is not None:
            terminal.close()


@contextmanager
def _null_event_sink() -> Iterator[None]:
    yield


@dataclass
class AIConfirmationWait:
    prompt: str
    wait_type: str
    event: Any
    accepted: bool | None = None
    stop: threading.Event | None = None

    def __init__(self, *, prompt: str, wait_type: str) -> None:
        self.prompt = prompt
        self.wait_type = wait_type
        self.event = threading.Event()
        self.accepted = None


def _format_ai_confirmation_prompt(wait: AIConfirmationWait) -> str:
    label = "运行后检查" if wait.wait_type == "post_run_inspection" else "人工确认"
    guidance = "要继续请输入“继续”，要停止请输入“停止”；其他输入会作为反馈交给 AI。"
    if wait.wait_type == "manual_confirm":
        guidance = "请在当前已打开的 Playwright 浏览器窗口完成操作；完成后回到这里输入“继续”，也可以直接说明当前操作已完成或可以继续；要停止输入“停止”。"
    elif wait.wait_type == "post_run_inspection":
        guidance = "请检查当前 Playwright 浏览器窗口和运行产物；确认通过后输入“继续”，要停止输入“停止”。"
    return f"[{label}] {wait.prompt}\n{guidance}"


def classify_ai_confirmation_reply(text: str) -> str:
    normalized = _normalize_confirmation_text(text)
    if not normalized:
        return "unclear"
    reject_tokens = (
        "停止",
        "stop",
    )
    approve_tokens = (
        "继续",
        "continue",
    )
    if normalized in reject_tokens:
        return "reject"
    if normalized in approve_tokens:
        return "approve"
    return "unclear"


def _deterministic_wait_decision(
    text: str,
    *,
    allow_natural_completion: bool,
    prompt: str = "",
    wait_type: str = "",
    context: dict[str, Any] | None = None,
) -> str | None:
    normalized = _normalize_confirmation_text(text)
    if not normalized:
        return "unclear"
    if _is_reject_confirmation(normalized):
        return "reject"
    if _has_wait_problem_signal(normalized):
        return "unclear"
    explicit_decision = classify_ai_confirmation_reply(text)
    if explicit_decision in {"approve", "reject"}:
        return explicit_decision
    if (
        allow_natural_completion
        and _has_wait_completion_signal(normalized)
        and _wait_context_allows_natural_completion(prompt=prompt, wait_type=wait_type, context=context)
    ):
        return "approve"
    return None


def _format_classifier_context(context: dict[str, Any]) -> str:
    return json.dumps(_sanitize_classifier_context(context), ensure_ascii=False, indent=2, default=str)


def _sanitize_classifier_context(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 4:
        return "<truncated>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 24:
                result["..."] = "<truncated>"
                break
            if item in (None, "", [], {}):
                continue
            result[str(key)] = _sanitize_classifier_context(item, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        items = [_sanitize_classifier_context(item, _depth=_depth + 1) for item in list(value)[:8]]
        if len(value) > 8:
            items.append("<truncated>")
        return items
    if isinstance(value, str):
        return value if len(value) <= 900 else value[:900] + "...<truncated>"
    if isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _wait_context_allows_natural_completion(
    *,
    prompt: str = "",
    wait_type: str = "",
    context: dict[str, Any] | None = None,
) -> bool:
    normalized_wait_type = str(wait_type or "").strip().lower()
    if normalized_wait_type in {"manual_confirm", "post_run_inspection"}:
        return True
    if _context_has_active_wait(context or {}):
        return True
    context_text = _normalize_confirmation_text(
        " ".join(
            (
                str(prompt or ""),
                json.dumps(_sanitize_classifier_context(context or {}), ensure_ascii=False, default=str),
            )
        )
    )
    if not context_text:
        return False
    wait_tokens = (
        "人工确认",
        "等待确认",
        "manual_confirm",
        "manualconfirm",
        "active_wait",
        "post_run_inspection",
        "等待用户",
        "用户确认",
        "人工操作",
        "人工介入",
        "暂停",
        "确认",
        "继续",
    )
    return any(token in context_text for token in wait_tokens)


def _context_has_active_wait(context: dict[str, Any]) -> bool:
    active_wait = context.get("active_wait")
    if isinstance(active_wait, dict) and any(active_wait.values()):
        return True
    client_context = context.get("client_context")
    if isinstance(client_context, dict):
        nested_wait = client_context.get("active_wait")
        if isinstance(nested_wait, dict) and any(nested_wait.values()):
            return True
        client = client_context.get("client")
        if isinstance(client, dict) and str(client.get("pending_approval_kind") or "") == "active_wait":
            return True
    client = context.get("client")
    return isinstance(client, dict) and str(client.get("pending_approval_kind") or "") == "active_wait"


def _normalize_confirmation_text(text: str) -> str:
    return re.sub(r"[\s。！？!?,，；;：:、.]+", "", str(text).strip().lower())


def _is_reject_confirmation(normalized: str) -> bool:
    reject_tokens = {
        "停止",
        "停止吧",
        "停下",
        "取消",
        "终止",
        "不继续",
        "别继续",
        "stop",
        "cancel",
    }
    return normalized in reject_tokens


def _has_wait_problem_signal(normalized: str) -> bool:
    text = normalized
    for phrase in ("没问题", "没有问题", "无问题", "页面没问题"):
        text = text.replace(phrase, "")
    problem_tokens = (
        "不对",
        "不行",
        "不正确",
        "错误",
        "报错",
        "失败",
        "有问题",
        "问题",
        "没填",
        "没有填",
        "没填写",
        "没有填写",
        "没录入",
        "没有录入",
        "漏",
        "缺",
        "无法",
        "不能",
        "卡住",
        "还是没有",
        "没完成",
        "没有完成",
        "未完成",
        "没处理",
        "没有处理",
        "未处理",
        "没成功",
        "没有成功",
        "未成功",
        "不通过",
        "异常",
        "没登录",
        "未登录",
        "登录不了",
        "进不去",
        "没进去",
        "没有进去",
    )
    return any(token in text for token in problem_tokens)


def _has_wait_completion_signal(normalized: str) -> bool:
    completion_tokens = (
        "已经登录",
        "已登录",
        "登录进去了",
        "已经登陆",
        "已登陆",
        "登陆进去了",
        "已经进去了",
        "进去了",
        "已到",
        "已经到",
        "到页面了",
        "到了",
        "看到了",
        "完成",
        "已完成",
        "已经完成",
        "搞定",
        "好了",
        "可以了",
        "行了",
        "确认了",
        "确认通过",
        "操作完成",
        "操作完了",
        "弄好了",
        "弄完了",
        "做完了",
        "处理好了",
        "处理完",
        "处理完成",
        "已经处理",
        "已处理",
        "可以继续",
        "接着弄",
        "接着",
        "继续运行",
        "继续吧",
        "ok",
        "okay",
        "done",
        "页面没问题",
        "没有问题",
        "没问题",
        "通过了",
    )
    return any(token in normalized for token in completion_tokens)


def _parse_slash_command(text: str) -> tuple[str, str] | None:
    match = SLASH_COMMAND_RE.fullmatch(str(text).rstrip())
    if match is None:
        return None
    return match.group(1), (match.group(2) or "").strip()


def reconcile_image_placeholders(
    text: str,
    attachments: list[ImageAttachment],
    *,
    preserve_when_absent: bool = True,
) -> tuple[str, list[ImageAttachment]]:
    text, attachments, _ = reconcile_pending_image_attachments(
        text,
        attachments,
        [True] * len(attachments),
        preserve_when_absent=preserve_when_absent,
    )
    return text, attachments


def reconcile_pending_image_attachments(
    text: str,
    attachments: list[ImageAttachment],
    placeholder_required: list[bool],
    *,
    preserve_when_absent: bool = True,
) -> tuple[str, list[ImageAttachment], list[bool]]:
    if not attachments:
        return text, [], []

    required = list(placeholder_required[: len(attachments)])
    if len(required) < len(attachments):
        required.extend([True] * (len(attachments) - len(required)))

    matches = list(IMAGE_PLACEHOLDER_RE.finditer(text))
    if not matches:
        kept = [
            (attachment, is_required)
            for attachment, is_required in zip(attachments, required, strict=True)
            if preserve_when_absent or not is_required
        ]
        return text, [item[0] for item in kept], [item[1] for item in kept]

    kept_attachments: list[ImageAttachment] = []
    kept_required: list[bool] = []
    next_index_by_old_index: dict[int, int] = {}
    used_old_indexes: set[int] = set()
    for match in matches:
        old_index = int(match.group(1))
        if old_index < 1 or old_index > len(attachments) or old_index in used_old_indexes:
            continue
        used_old_indexes.add(old_index)
        kept_attachments.append(attachments[old_index - 1])
        kept_required.append(required[old_index - 1])
        next_index_by_old_index[old_index] = len(kept_attachments)

    for old_index, (attachment, is_required) in enumerate(zip(attachments, required, strict=True), start=1):
        if is_required or old_index in used_old_indexes:
            continue
        kept_attachments.append(attachment)
        kept_required.append(is_required)
        next_index_by_old_index[old_index] = len(kept_attachments)

    if not kept_attachments:
        return text, [], []

    def replace(match: re.Match[str]) -> str:
        old_index = int(match.group(1))
        next_index = next_index_by_old_index.get(old_index)
        if next_index is None:
            return match.group(0)
        return image_attachment_placeholder(next_index)

    return IMAGE_PLACEHOLDER_RE.sub(replace, text), kept_attachments, kept_required


def _split_stream_event(event: Any) -> tuple[str | None, Any]:
    if isinstance(event, tuple) and len(event) == 2 and isinstance(event[0], str):
        return event[0], event[1]
    return None, event


def _stream_message_text(payload: Any) -> str:
    message = payload[0] if isinstance(payload, tuple) and payload else payload
    if not _is_ai_stream_message(message):
        return ""
    content = getattr(message, "content", "")
    return message_content_to_text(content)


def _is_ai_stream_message(message: Any) -> bool:
    if isinstance(message, AIMessageChunk):
        return True
    return str(getattr(message, "type", "")).lower() == "ai"


@wrap_model_call(state_schema=AITerminalState, name="AITerminalImageAttachmentMiddleware")
def inject_image_attachments_for_model(
    request: ModelRequest[Any],
    handler: Any,
) -> ModelResponse[Any]:
    messages = expand_messages_image_attachments_for_model(list(request.messages))
    return handler(request.override(messages=messages))
