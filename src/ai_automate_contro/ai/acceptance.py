"""Independent verification of one explicitly requested plan run."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from ai_automate_contro.ai.acceptance_export import ExportEvidence, compare_export, validate_export
from ai_automate_contro.ai.plan_quality import compute_plan_signature
from ai_automate_contro.ai.run_turn import verify_raw_call
from ai_automate_contro.ai.plan_tools import plan_run_hooks, resolve_plan_path
from ai_automate_contro.ai.terminal_tool_registry import AI_TERMINAL_TOOL_SPECS
from ai_automate_contro.engine.actions.files import json_write_observer
from ai_automate_contro.plans.loader import load_plan


TOOLS = ("read_plan_package", "inspect_web_page", "validate_plan", "review_plan_quality", "run_plan")


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("验收文件包含重复字段")
    return data


def _strings(value, keys):
    return isinstance(value, dict) and set(value) == set(keys) and all(
        isinstance(value[k], str) and value[k].strip() for k in keys
    )


def _read_spec(source):
    data = (dict(source) if isinstance(source, dict) else
            json.loads(Path(source).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique))
    if not isinstance(data, dict):
        raise ValueError("验收文件必须是 JSON 对象")
    return data


def _load(source):
    data = _read_spec(source)
    extra = {}
    if "export_check" in data:
        spec = data.pop("export_check")
        validate_export(spec)
        extra["export_check"] = spec.copy()
    checks = data.pop("checks", None)
    if not _strings(data, ("plan_path", "session", "page", "url")):
        raise ValueError("验收文件需要 plan_path、session、page、url 和 checks")
    url = urlsplit(data["url"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        raise ValueError("验收 URL 必须是无凭据的 HTTP(S) 地址")
    if not isinstance(checks, list) or not checks or not all(_strings(c, ("selector", "text")) for c in checks):
        raise ValueError("checks 必须包含非空的 selector 和 text")
    if len({c["selector"] for c in checks}) != len(checks):
        raise ValueError("验收选择器不能重复")
    return dict(data, plan_path=str(browser_entry(data["plan_path"])), checks=checks, **extra)


def plan_entry(path, expected):
    entry = resolve_plan_path(path).resolve(strict=True)
    parts = [part.casefold() for part in entry.parts]
    if ("output", "debug") in zip(parts, parts[1:]) or entry.parent.name.casefold() in {"source-copy", "injected-plan"}:
        raise ValueError("不能验收调试副本")
    if entry.name != "plan.json" or load_plan(entry).get("automation_type") != expected:
        raise ValueError(f"独立验收需要已有 {expected} 计划")
    return entry


def browser_entry(path):
    return plan_entry(path, "browser")


def load_acceptance(path, task, thread_id, turn_id):
    data = _read_spec(path)
    if not isinstance(data.get("plan_path"), str) or not data["plan_path"].strip():
        raise ValueError("验收文件需要 plan_path")
    entry = resolve_plan_path(data["plan_path"])
    if load_plan(entry).get("automation_type") == "desktop":
        from ai_automate_contro.ai.acceptance_desktop import DesktopAcceptance
        return DesktopAcceptance(data, task, thread_id, turn_id)
    return BrowserAcceptance(data, task, thread_id, turn_id)


# One synchronous sample prevents combining values from different navigations.
_SAMPLE = """({selectors, spec}) => {
    function visible(el) {
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 &&
            el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    }
    function unique(root, selector) {
        const nodes = root.querySelectorAll(selector);
        return nodes.length === 1 && visible(nodes[0]) ? nodes[0] : null;
    }
    const checks = selectors.map(selector => {
        const matches = document.querySelectorAll(selector);
        if (matches.length !== 1) return {count: matches.length};
        const el = matches[0], shown = visible(el);
        return {count: 1, visible: shown, text: shown ? el.innerText : null};
    });
    const sample = {url: location.href, checks};
    if (spec) {
        const total = unique(document, spec.total);
        let complete = !!total;
        const rows = Array.from(document.querySelectorAll(spec.rows), row => {
            const id = unique(row, spec.id), amount = unique(row, spec.amount);
            if (!visible(row) || !id || !amount || id === amount) complete = false;
            return {id: id?.innerText, amount: amount?.innerText};
        });
        sample.export = {complete, rows, total_text: total?.innerText};
    }
    return sample;
}"""


class AcceptanceStream:
    """Compare SDK deltas with LangChain's potentially repaired tool call."""

    def __init__(self):
        self.attempt = 0
        self.finish = None
        self.parts = []
        self.error = ""

    def observe(self, attempt, data):
        if attempt != self.attempt:
            self.attempt = attempt
            self.finish = None
            self.parts.clear()
            self.error = ""
        try:
            choices = data["choices"]
            if choices == [] and data.get("usage") is not None:
                return
            choice, = choices
            if not attempt or choice["index"] != 0 or self.finish is not None:
                raise ValueError("验收流选择或结束帧异常")
            delta = choice["delta"]
            if delta.get("function_call"):
                raise ValueError("验收不支持旧式函数调用")
            if delta.get("tool_calls"):
                call, = delta["tool_calls"]
                if call["index"] != 0 or call.get("type") not in (None, "function"):
                    raise ValueError("验收流工具调用异常")
                function = call["function"]
                self.parts.append((call.get("id"), function.get("name"), function.get("arguments")))
            self.finish = choice.get("finish_reason")
        except Exception as error:
            self.error = f"无法核验验收流。{error}"

    def verify(self, calls):
        if self.error:
            raise ValueError(self.error)
        if not calls and not self.parts and self.finish == "stop":
            return
        if self.finish != "tool_calls" or not self.parts or len(calls) != 1:
            raise ValueError("验收流缺少匹配的结束帧")
        verify_raw_call(self.parts, calls[0])


class PlanAcceptance:
    quality_context = None

    def __init__(self, path, task, thread_id, turn_id):
        self.spec = self.load(path)
        self.entry = Path(self.spec["plan_path"])
        self.export = ExportEvidence(self.entry, self.spec["export_check"]) if "export_check" in self.spec else None
        self.signature = compute_plan_signature(self.entry)
        self.task = task
        self.identity = dict(thread_id=thread_id, turn_id=turn_id, plan_signature=self.signature,
                             conditions_sha256=sha256(json.dumps(self.spec, sort_keys=True).encode()).hexdigest())
        self.lock = Lock()
        self.reviewed = False
        self.started = False
        self.blocked = ""
        self.cancellation = None
        self.observed = None
        self.issue = ""
        self.snapshot = None
        self.file_hashes = {}
        self.report_path = None

    def _pre_run(self):
        pass

    def _check_call(self, call):
        if self.cancellation is not None and self.cancellation.is_set():
            raise ValueError("已取消交互验收")
        name = call["name"]
        if name not in self.tools or not call.get("id"):
            raise ValueError("验收期间禁止此工具或缺少调用标识")
        args = AI_TERMINAL_TOOL_SPECS[name].args_schema.model_validate(call["args"], strict=True)
        self._check_args(name, args)
        if name in ("inspect_web_page", "inspect_desktop"):
            return
        if resolve_plan_path(args.plan_path) != self.entry:
            raise ValueError("验收计划路径不匹配")
        if name == "run_plan":
            if args.variable_overrides or self.started or not self.reviewed:
                raise ValueError("验收须先通过本轮质量复查，仅能运行一次且不能覆盖变量")
            if compute_plan_signature(self.entry) != self.signature:
                raise ValueError("计划签名已变化，须重新提交验收条件")

    def guard_response(self, response, stream):
        # Reject the entire batch before HITL can checkpoint any of its calls.
        try:
            calls = []
            for message in response.result:
                if isinstance(message, AIMessage):
                    if message.invalid_tool_calls:
                        raise ValueError("验收工具调用无效")
                    calls.extend(message.tool_calls)
            stream.verify(calls)
            if calls:
                self._check_call(calls[0])
        except Exception as error:
            self.blocked = str(error)
            return ModelResponse(result=[AIMessage(content=f"验收已拦截。{error}")])
        return response

    def dispatch(self, request, handler):
        call = request.tool_call
        name = call["name"]
        try:
            with self.lock:
                self._check_call(call)
                if name == "run_plan":
                    self._pre_run()
                    self.started = True
        except Exception as error:
            self.blocked = str(error)
            return ToolMessage(tool_call_id=call["id"], name=name, status="error", content=str(error))
        if name == "review_plan_quality":
            self.reviewed = False
            args = dict(call["args"], user_request=self.task)
            message = handler(request.override(tool_call=dict(call, args=args)))
            if message.status == "success":
                result = json.loads(message.content)
                self.reviewed = result.get("ok") is True and result.get("plan_signature") == self.signature
            return message
        if name != "run_plan":
            return handler(request)
        interrupted = self.cancellation.is_set if self.cancellation is not None else None
        token = plan_run_hooks.set((self.line, self.observe, interrupted))
        write_token = json_write_observer.set(self.export.written) if self.export else None
        try:
            message = handler(request)
        finally:
            if write_token is not None:
                json_write_observer.reset(write_token)
            plan_run_hooks.reset(token)
        if message.status == "success":
            result = json.loads(message.content)
            if result.get("error_type") == "RunBlocked":
                self.blocked = result["error"]
            result["acceptance"] = self.record(result)
            return message.model_copy(update={"content": json.dumps(result, ensure_ascii=False)})
        return message

    def _verify_run(self, directory, result):
        if compute_plan_signature(self.entry) != self.signature:
            raise ValueError("运行后计划签名变化")
        for filename in ("state.json", "result.json"):
            raw = (directory / filename).read_bytes()
            data = json.loads(raw, object_pairs_hook=_unique)
            if any(data.get(k) != result[k] for k in ("status", "plan_path", "output_dir", "run_name")):
                raise ValueError(f"{filename} 与运行身份不符")
            if filename == "result.json" and data != result:
                raise ValueError("result.json 与本次结果不符")
            self.file_hashes[filename] = sha256(raw).hexdigest()

    def record(self, payload):
        run_id = payload.get("run_id")
        result = payload.get("result") or {}
        path = result.get("output_dir") or payload.get("latest_state", {}).get("output_dir")
        if self.cancellation is not None and self.cancellation.is_set():
            self.blocked = "已取消交互验收"
        if self.blocked or result.get("status") == "stopped":
            verdict, reason = "blocked", self.blocked or "运行停止"
        elif payload.get("ok") is not True:
            verdict, reason = "automation_error", payload.get("error", "计划执行失败")
        else:
            verdict, reason = "insufficient_evidence", "缺少本次运行目录"
        try:
            if path:
                directory = Path(path)
                if (not run_id or directory.parent != (self.entry.parent / "output").resolve()
                        or not directory.name.endswith("-" + run_id)):
                    raise ValueError("运行目录与验收计划不符")
                if payload.get("ok") is True:
                    if result.get("plan_path") != str(self.entry) or result.get("status") != "passed":
                        raise ValueError("执行结果与验收计划不符")
                    self._verify_run(directory, result)
                    if not self.blocked:
                        try:
                            if self.export:
                                raw = self.export.verify(directory)
                                self.observed = dict(self.observed or {}, file=json.loads(raw, object_pairs_hook=_unique))
                            verdict, reason = self._compare()
                        except (OSError, ValueError) as error:
                            verdict, reason = "insufficient_evidence", f"{self.issue} {error}".strip()
                report = dict(self.identity, scope="run", task=self.task, conditions=self.spec, run_id=run_id,
                              output_dir=path, observed=self.observed, evidence_sha256=self.file_hashes,
                              verdict=verdict, reason=reason, execution_error=payload.get("error"))
                if self.export and self.export.digest:
                    report["evidence_sha256"] = {**self.file_hashes, "json/" + self.export.path.name: self.export.digest}
                raw = json.dumps(report, ensure_ascii=False, indent=2).encode()
                target = directory / "acceptance.json"
                with target.open("xb") as stream:
                    stream.write(raw)
                self.report_path = target
                self.file_hashes[target.name] = sha256(raw).hexdigest()
        except Exception as error:
            if verdict not in ("blocked", "automation_error"):
                verdict = "insufficient_evidence"
            reason = f"{reason} {error}".strip()
        self.snapshot = dict(scope="run", verdict=verdict, reason=reason, run_id=run_id,
                             report_path=str(self.report_path) if self.report_path else None)
        return self.snapshot

    def finish(self, pending):
        summary = dict(self.snapshot or dict(verdict="insufficient_evidence", reason="没有本轮运行证据",
                                             run_id=None, report_path=None), scope="turn", **self.identity)
        if self.cancellation is not None and self.cancellation.is_set():
            self.blocked = "已取消交互验收"
        if self.blocked or pending:
            summary.update(verdict="blocked", reason=self.blocked or "等待审批")
        elif summary["verdict"] in ("passed", "product_defect"):
            try:
                if compute_plan_signature(self.entry) != self.signature:
                    raise ValueError("验收结束前计划签名变化")
                if self.export:
                    self.export.verify(self.report_path.parent)
                for name, digest in self.file_hashes.items():
                    if sha256(self.report_path.with_name(name).read_bytes()).hexdigest() != digest:
                        raise ValueError(f"验收证据已变化 {name}")
            except Exception as error:
                summary.update(verdict="insufficient_evidence", reason=str(error))
        return summary


class BrowserAcceptance(PlanAcceptance):
    line = "browser"
    tools = TOOLS
    load = staticmethod(_load)

    def inputs(self, tools):
        prompt = (
            f"仅验收已有计划 {self.entry}。可探测 {self.spec['url']}。逐次调用 validate_plan、"
            "review_plan_quality、run_plan，每轮只调用一个工具。不得更改计划或覆盖变量。"
            "运行结束前保留页面供独立取证。运行只能一次，等待或失败时停止。"
            "以工具返回的 acceptance 为运行快照，如实报告，不能凭执行成功推断业务通过。"
        )
        return SystemMessage(content=prompt), [tool for tool in tools if tool.name in TOOLS]

    def _check_args(self, name, args):
        if name == "inspect_web_page":
            if args.url != self.spec["url"]:
                raise ValueError("只能探测验收目标 URL")

    def observe(self, state):
        try:
            page = state.require_session(self.spec["session"]).require_page(self.spec["page"])
            self.observed = page.evaluate(_SAMPLE, dict(
                selectors=[c["selector"] for c in self.spec["checks"]], spec=self.spec.get("export_check")
            ))
        except Exception as error:
            self.issue = str(error)

    def _compare(self):
        if not self.observed or self.observed.get("url") != self.spec["url"]:
            return "insufficient_evidence", self.issue or "缺少验收页面或 URL 不符"
        actual = self.observed["checks"]
        expected = self.spec["checks"]
        if len(actual) != len(expected) or not all(
            c.get("count") == 1 and c.get("visible") is True and isinstance(c.get("text"), str) for c in actual
        ):
            return "insufficient_evidence", "未能取得全部唯一可见元素的文本"
        if self.export:
            issue = compare_export(self.observed["export"], self.observed["file"], self.spec["export_check"]["prefix"])
            if issue:
                return "product_defect", issue
        if any(a["text"] != e["text"] for a, e in zip(actual, expected)):
            return "product_defect", "页面文本与期望不符"
        return "passed", ""
