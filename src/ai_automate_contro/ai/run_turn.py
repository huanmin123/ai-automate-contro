"""Keep AI execution reservations through the final model response."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from functools import wraps
import json
from pathlib import Path
from threading import Event, Lock

from ai_automate_contro.ai.run_recovery import RunBlocked, RunJournal
from ai_automate_contro.debug.workspace_io import read_debug_manifest
from ai_automate_contro.support.evidence_json import unique_fields
from ai_automate_contro.support.paths import path_from_text


current_turn: ContextVar[RunTurn | None] = ContextVar("execution_turn", default=None)
_call: ContextVar[tuple | None] = ContextVar("execution_call", default=None)
RECOVERY = "请用 main.py ai recovery list 核实运行，禁止自动重试。"


def debug_source(workspace: Path) -> Path:
    manifest = read_debug_manifest(workspace)
    package = workspace.parent.parent.parent
    expected = {
        "plan_path": package / "plan.json",
        "source_copy_dir": workspace / "source-copy",
        "injected_plan_dir": workspace / "injected-plan",
    }
    if (workspace.parent != package / "output/debug" or
            any(Path(manifest[key]).resolve(strict=True) != path for key, path in expected.items())):
        raise RunBlocked(f"调试工作区与原件不匹配：{workspace}")
    return expected["plan_path"]


def source_for(entry: Path) -> Path:
    while entry.parent.name.casefold() in {"injected-plan", "source-copy"}:
        workspace = entry.parent.parent
        if workspace.parent.name.casefold() != "debug" or workspace.parent.parent.name.casefold() != "output":
            break
        entry = debug_source(workspace)
    return entry


@contextmanager
def plan_call(call, thread_id, turn_id):
    turn = current_turn.get()
    if turn is None or turn.cancelled():
        raise RunBlocked("终端运行轮次不存在或已停止。")
    if call["name"] in ("run_debug_plan", "propose_debug_fix"):
        source_for(debug_source(path_from_text(call["args"]["workspace"]).resolve(strict=True)))
    token = _call.set((thread_id, turn_id, call["id"]))
    try:
        yield
    finally:
        _call.reset(token)


class RepairableArguments(ValueError):
    """A complete, uniquely identified batch rejected before dispatch."""

    def __init__(self, calls: list[dict[str, str]], errors: dict[str, str]):
        self.calls = calls
        self.errors = errors
        super().__init__("；".join(f"{key}: {value}" for key, value in errors.items()))


class StreamEnd:
    """Require a matching finish frame before dispatching any ordinary tool call."""

    def __init__(self, *, recovery_required=False):
        self.hint = RECOVERY if recovery_required else ""
        self.error = ""
        self.parts = {}
        self.attempt = self.finish = None
        self.invalid = False
        self.has_text = False

    def observe(self, attempt, data):
        if self.attempt != attempt:
            self.attempt, self.finish, self.invalid = attempt, None, False
            self.parts.clear()
            self.has_text = False
        try:
            choices = data["choices"]
            if choices == [] and data.get("usage") is not None:
                return
            choice, = choices
            if not attempt or self.finish is not None or choice["index"] != 0:
                self.invalid = True
            delta = choice["delta"]
            if delta.get("content") or delta.get("refusal"):
                self.has_text = True
            if delta.get("function_call"):
                self.invalid = True
            for call in delta.get("tool_calls") or []:
                index = call["index"]
                if type(index) is not int or index < 0 or call.get("type") not in (None, "function"):
                    self.invalid = True
                function = call["function"]
                self.parts.setdefault(index, []).append(
                    (call.get("id"), function.get("name"), function.get("arguments"))
                )
            self.finish = choice.get("finish_reason")
        except Exception:
            self.invalid = True

    def single_progress(self, response):
        """Verify identity only. A length-limited call must never be dispatched."""
        if self.error or self.invalid or self.has_text or list(self.parts) != [0]:
            return None
        message = response.result[-1]
        calls = [*message.tool_calls, *message.invalid_tool_calls]
        if message.content or len(calls) != 1:
            return None
        try:
            raw = _raw_call(self.parts[0])
        except (TypeError, ValueError):
            return None
        if (raw["name"] == calls[0]["name"] == "update_work_plan"
                and raw["id"] == calls[0]["id"] and raw["arguments"].strip()):
            return raw
        return None

    def verify(self, response):
        if self.error:
            raise ValueError(f"{self.error} {self.hint}")
        message = response.result[-1]
        # LangChain splits invalid calls into a separate list. Its streaming
        # parser can also turn broken JSON into a seemingly valid partial dict.
        calls = [*message.tool_calls, *message.invalid_tool_calls]
        expected = "tool_calls" if calls else "stop"
        if (self.invalid or self.finish != expected
                or list(self.parts) != list(range(len(calls)))):
            raise ValueError(f"模型响应不完整。{self.hint}")
        parsed = {call["id"]: call for call in calls}
        if len(parsed) != len(calls):
            raise ValueError(f"同批工具调用 ID 重复，无法配对结果。{self.hint}")
        invalid = {call["id"] for call in message.invalid_tool_calls}
        errors = {}
        try:
            raw = [_raw_call(parts) for parts in self.parts.values()]
            for group in (message.tool_calls, message.invalid_tool_calls):
                ids = {call["id"] for call in group}
                if [r["id"] for r in raw if r["id"] in ids] != [c["id"] for c in group]:
                    raise ValueError("原始工具调用与解析结果不一致")
            for call in raw:
                identifier = call["id"]
                result = parsed[identifier]
                if call["name"] != result["name"] or (
                    identifier in invalid and call["arguments"] != result["args"]
                ):
                    raise ValueError("原始工具调用与解析结果不一致")
                try:
                    _verify_arguments(call, result)
                except (json.JSONDecodeError, _NonObjectArguments) as error:
                    errors[identifier] = str(error)
        except (TypeError, ValueError) as error:
            raise ValueError(f"工具参数不完整。{error} {self.hint}") from error
        if errors:
            if self.hint:
                raise ValueError(f"工具参数不完整。{next(iter(errors.values()))} {self.hint}")
            raise RepairableArguments(raw, errors)


class _NonObjectArguments(ValueError):
    pass


def _raw_call(parts):
    identifier, name, arguments = ("".join(s for s in field if s is not None) for field in zip(*parts))
    if not identifier.strip() or not name.strip() or all(part[2] is None for part in parts):
        raise ValueError("原始工具调用缺少 ID、名称或参数")
    return {"id": identifier, "name": name, "arguments": arguments}


def _verify_arguments(call, parsed):
    args = json.loads(call["arguments"], object_pairs_hook=unique_fields)
    encoded = json.dumps(args, sort_keys=True, allow_nan=False)
    if not isinstance(args, dict):
        raise _NonObjectArguments("工具参数必须是 JSON 对象")
    if encoded != json.dumps(parsed["args"], sort_keys=True):
        raise ValueError("原始工具调用与解析结果不一致")


def verify_raw_call(parts, parsed):
    call = _raw_call(parts)
    if call["id"] != parsed["id"] or call["name"] != parsed["name"]:
        raise ValueError("原始工具调用与解析结果不一致")
    _verify_arguments(call, parsed)


class RunTurn:
    def __init__(self, terminal, stop):
        self.terminal = terminal
        self.stop = stop
        self.stack = ExitStack()
        self.lock = Lock()
        self.closed = False
        self.started = False
        self._run_ids: list[str] = []
        self.final_stop = False
        self.finished = False
        self.business_calls = 0
        self.argument_failures = 0
        self.progress_regenerated = False
        self.pending_plan_check = False
        self.plan_reference = None
        self.plan_offer = None
        self.shown_plan_refs: set[tuple[str, str]] = set()
        self.next_model_steps = None
        self.successes = []

    def recovery_hint(self) -> str:
        with self.lock:
            ids = tuple(self._run_ids)
        if not ids:
            return ""
        return "\n".join([
            "本轮已进入计划执行，禁止自动重试。请在同一项目中核实运行。",
            *(f"python main.py ai recovery show {run_id}" for run_id in ids),
        ])

    def cancelled(self):
        return self.closed or self.stop.is_set()

    @contextmanager
    def execution(self, root, entry, directory, run_id):
        from ai_automate_contro.ai.plan_quality import compute_plan_signature

        call = _call.get()
        if call is None:
            raise RunBlocked("缺少终端计划调用身份。")
        thread_id, turn_id, call_id = call
        source = source_for(entry.resolve())
        signature = compute_plan_signature(entry)
        # The worker owns the lease until execution returns. Only then can the
        # graph thread take over settlement, even if the consumer exited early.
        with ExitStack() as local:
            reservation = local.enter_context(RunJournal(root).reserve(
                run_id=run_id, source=source, entry=entry, output_dir=directory,
                signature=signature, thread_id=thread_id, turn_id=turn_id, call_id=call_id,
            ))
            with self.lock:
                cancelled = self.cancelled()
                if not cancelled:
                    self.started = True
                    self._run_ids.append(run_id)
                    self.final_stop = False
            if cancelled:
                # Settle before raising. Exceptional reservation exits stay unknown.
                reservation.not_started()
                local.close()
                raise RunBlocked("终端运行轮次已停止。")
            outcome = {}
            try:
                yield outcome
            finally:
                with self.lock:
                    if not self.closed:
                        self.stack.enter_context(local.pop_all())
                        if outcome.get("passed"):
                            self.successes.append(reservation)

    def close(self, normal):
        with self.lock:
            self.closed = True
            if normal and self.finished and self.final_stop and not self.stop.is_set():
                for reservation in self.successes:
                    reservation.completed()
        self.stack.close()


def protected_turn(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        stop = kwargs.get("turn_stop") or kwargs.get("verification_stop") or Event()
        outer = current_turn.get()
        if outer is not None and outer.terminal is self:
            return method(self, *args, **kwargs)
        turn = RunTurn(self, stop)
        with self._ensure_turn_lock():
            if not hasattr(self, "_execution_turns"):
                self._execution_turns = set()
            self._execution_turns.add(turn)
        token = current_turn.set(turn)
        normal = False
        try:
            result = method(self, *args, **kwargs)
            normal = True
            return result
        finally:
            current_turn.reset(token)
            try:
                turn.close(normal)
            finally:
                with self._ensure_turn_lock():
                    self._execution_turns.remove(turn)
                    close = not self._execution_turns and getattr(self, "_close_after_runs", False)
                    if close:
                        self._close_after_runs = False
                if close:
                    self._close_checkpoint_connection()
    return wrapper


def cancel_runs(terminal, *, closing=False):
    with terminal._ensure_turn_lock():
        active = getattr(terminal, "_execution_turns", ())
        if not active:
            return False
        for turn in active:
            turn.stop.set()
        if closing:
            terminal._close_after_runs = True
    with terminal._ai_confirmation_lock:
        wait = terminal._ai_confirmation
        if wait is not None:
            wait.accepted = False
            wait.event.set()
    return True
