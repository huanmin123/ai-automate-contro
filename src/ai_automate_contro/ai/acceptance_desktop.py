"""Independent Windows UIA evidence for an explicitly requested desktop run."""
from __future__ import annotations

from contextlib import closing
import json
import sys

from langchain_core.messages import SystemMessage

from ai_automate_contro.ai.acceptance import PlanAcceptance, _read_spec, _strings, plan_entry
from ai_automate_contro.ai.acceptance_export import validate_filename
from ai_automate_contro.ai.tool_schemas import InspectDesktopArgs
from ai_automate_contro.engine.desktop.backends.native import NativeDesktopBackend


_DEPTH = 6
_LIMIT = 200
_CAPABILITIES = ("window_list", "elements", "get_text")


def _identity(window):
    return (isinstance(window, dict) and set(window) == {"id", "pid", "title"}
            and all(type(window[k]) is int and window[k] > 0 for k in ("id", "pid"))
            and isinstance(window["title"], str) and bool(window["title"].strip()))


def _load(source):
    if sys.platform != "win32":
        raise ValueError("桌面独立验收仅支持 Windows 原生 UIA")
    data = _read_spec(source)
    window = data.pop("window", None)
    export = data.pop("export_check", None)
    checks = data.pop("checks", None)
    if not _strings(data, ("plan_path", "session")) or not _identity(window):
        raise ValueError("桌面验收需要 plan_path、session 和包含正整数 id、pid 及标题 title 的 window")
    if not _strings(export, ("path",)):
        raise ValueError("桌面验收需要 export_check.path")
    validate_filename(export["path"])
    if not isinstance(checks, list) or not checks:
        raise ValueError("桌面验收需要非空 checks")
    fields, locators = set(), set()
    for check in checks:
        item = dict(check) if isinstance(check, dict) else {}
        locator = item.pop("locator", None)
        if not _strings(item, ("field", "text")) or not (
            _strings(locator, ("automation_id", "control_type")) or _strings(locator, ("runtime_id", "control_type"))
        ) or locator.get("runtime_id", "").startswith("element:"):
            raise ValueError("每项需要 field、text 和 control_type 加 automation_id 或原生 runtime_id")
        fields.add(item["field"])
        locators.add(tuple(sorted(locator.items())))
    if len(fields) != len(checks) or len(locators) != len(checks):
        raise ValueError("桌面验收字段和控件定位不能重复")
    return dict(data, plan_path=str(plan_entry(data["plan_path"], "desktop")),
                window=window, checks=checks, export_check=export)


def _match_window(window, target):
    if not isinstance(window, dict) or window.get("visible") is not True:
        raise ValueError("未取得可见目标窗口")
    identity = {k: window.get(k) for k in target}
    if not _identity(identity) or identity != target:
        raise ValueError("窗口 HWND、PID 或标题不匹配")
    return identity


def _live_window(backend, target):
    windows = [w for w in backend.list_windows() if w.get("id") == target["id"]]
    if len(windows) != 1 or backend.last_window_list_error:
        raise ValueError(backend.last_window_list_error or "未找到唯一目标窗口")
    return _match_window(windows[0], target)


def _read_controls(sample, checks, values):
    nodes = sample.get("elements")
    if (sample.get("ok") is not True or sample.get("fallback_used") or sample.get("truncated") is not False
            or not isinstance(nodes, list) or not nodes or len(nodes) >= _LIMIT
            or sample.get("total_count") != len(nodes) or sample.get("count") != len(nodes)
            or any(type(n.get("depth")) is not int or not 0 <= n["depth"] < _DEPTH for n in nodes)):
        raise ValueError("控件树缺失、回退、截断或到达采样上限")
    seen = set()
    for check in checks:
        matches = [n for n in nodes if all(n.get(k) == v for k, v in check["locator"].items())]
        if len(matches) != 1 or matches[0].get("visible") is not True:
            raise ValueError(f"缺少唯一可见控件 {check['field']}")
        node = matches[0]
        token = node.get("runtime_id")
        if (not isinstance(token, str) or not token.strip() or token.startswith("element:")
                or token in seen or sum(n.get("runtime_id") == token for n in nodes) != 1
                or not isinstance(node.get("text"), str)):
            raise ValueError(f"控件身份或文本无效 {check['field']}")
        seen.add(token)
        values[check["field"]] = node["text"]


class DesktopAcceptance(PlanAcceptance):
    line = "desktop"
    tools = ("inspect_desktop", "validate_plan", "review_plan_quality", "run_plan")
    load = staticmethod(_load)

    def __init__(self, path, task, thread_id, turn_id):
        super().__init__(path, task, thread_id, turn_id)
        self.stage = 0
        self.quality_context = {}
        self.first_failure = ""
        self.diagnostics = {}

    def inputs(self, tools):
        prompt = (
            f"仅验收已有 Windows 桌面计划 {self.entry}。依次调用 inspect_desktop（仅传 include_windows=false）、"
            "validate_plan、review_plan_quality（只传 plan_path 和原始 user_request）、run_plan。"
            "一次一个工具，不覆盖变量，不重试。失败或等待立即停止。仅按返回的验收裁决报告结果。"
        )
        return SystemMessage(content=prompt), [tool for tool in tools if tool.name in self.tools]

    def _check_args(self, name, args):
        if self.blocked or self.stage >= len(self.tools) or name != self.tools[self.stage]:
            raise ValueError("桌面验收须依次通过本轮探测、校验和质量复查，仅运行一次")
        if name == "inspect_desktop" and args != InspectDesktopArgs(include_windows=False):
            raise ValueError("桌面验收仅允许探测能力，需设置 include_windows=false，其余使用默认值")
        if name == "review_plan_quality" and (args.evidence_summary or args.planned_output_path):
            raise ValueError("桌面验收不接受自填证据或交付路径")

    def _pre_run(self):
        with closing(NativeDesktopBackend()) as backend:
            _live_window(backend, self.spec["window"])

    def _advance(self, name, result):
        if result.get("ok") is not True:
            self.diagnostics = {k: result[k] for k in ("error", "errors", "issues", "validation_errors") if k in result}
            detail = json.dumps(self.diagnostics, ensure_ascii=False) if self.diagnostics else ""
            self.blocked = result.get("error") or f"{name} 未通过 {detail}".strip()
            return
        if name == "inspect_desktop":
            semantic = result["capability_matrix"]["capabilities"]["semantic"]
            if (result.get("platform") != "windows" or result.get("backend") != "native"
                    or result.get("window_error") or not all(semantic.get(k) is True for k in _CAPABILITIES)):
                self.blocked = result.get("window_error") or "本轮未证实 Windows 原生窗口、控件和文本能力"
                return
            self.quality_context["latest_desktop_inspection_semantic"] = {k: semantic[k] for k in _CAPABILITIES}
        if name == "review_plan_quality":
            if not self.reviewed:
                self.blocked = "本轮质量复查签名不符"
                return
            self.quality_context.update(latest_plan_quality_review_ok=True,
                                        latest_plan_quality_review_plan_path=str(self.entry),
                                        latest_plan_quality_review_signature=self.signature)
        self.stage += 1

    def dispatch(self, request, handler):
        message = super().dispatch(request, handler)
        name = request.tool_call["name"]
        if message.status != "success":
            self.blocked = self.blocked or str(message.content)
        elif name != "run_plan":
            try:
                self._advance(name, json.loads(message.content))
            except (KeyError, TypeError, AttributeError, ValueError) as error:
                self.blocked = f"{name} 结果无效 {error}"
        self.first_failure = self.first_failure or self.blocked
        # Only the status is needed by the model, even when execution failed.
        status = {"ok": not self.blocked}
        if name == "run_plan":
            verdict = self.snapshot["verdict"] if self.snapshot else "blocked"
            status.update(ok=verdict == "passed", acceptance={"verdict": verdict})
        return message.model_copy(update={"content": json.dumps(status)})

    def finish(self, pending):
        summary = super().finish(pending)
        if self.first_failure:
            summary["reason"] = self.first_failure
        if self.diagnostics:
            summary["diagnostics"] = self.diagnostics
        return summary

    def observe(self, state):
        try:
            session = state.require_desktop_session(self.spec["session"])
            if session.platform != "windows" or session.backend_name != "native":
                raise ValueError("验收需要 Windows 原生会话")
            target = self.spec["window"]
            _match_window(session.current_window, target)
            backend = session.backend
            self.observed = dict(window=_live_window(backend, target), values={})
            sample = backend.list_elements({"window_id": str(target["id"]), "title": target["title"]},
                                           max_depth=_DEPTH, max_elements=_LIMIT)
            _match_window(sample["window"], target)
            _live_window(backend, target)
            _read_controls(sample, self.spec["checks"], self.observed["values"])
        except Exception as error:
            self.issue = str(error) or type(error).__name__

    def _compare(self):
        observed = self.observed or {}
        data = observed.get("file")
        expected = {c["field"]: c["text"] for c in self.spec["checks"]}
        if (self.issue or observed.get("window") != self.spec["window"]
                or not isinstance(data, dict) or set(data) != {"window", "values"}
                or not _identity(data["window"]) or data["window"] != self.spec["window"]):
            return "insufficient_evidence", self.issue or "缺少本轮目标窗口或匹配的导出身份"
        values = observed.get("values")
        for sample in (values, data["values"]):
            if (not isinstance(sample, dict) or sample.keys() != expected.keys()
                    or not all(isinstance(v, str) for v in sample.values())):
                return "insufficient_evidence", "控件或导出文本字段不完整"
        if values != expected or data["values"] != values:
            return "product_defect", "控件实测文本、期望或导出不符"
        return "passed", ""
