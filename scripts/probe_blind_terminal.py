"""Run predeclared loopback tasks through the real terminal in an isolated process."""
from argparse import ArgumentParser
from contextlib import contextmanager
from dataclasses import dataclass
from getpass import getpass
import json
import logging
from pathlib import Path
import re
import sys
from threading import Lock
from unittest.mock import patch
from uuid import uuid4

from blind_cases import CASES, site
import probe_autonomous_terminal as base
from probe_autonomous_terminal import live, loop, require, save, terminal
from ai_automate_contro.ai.tool_repair import argument_errors
from ai_automate_contro.ai.plan_reference import TARGETS, encoded_reference
from ai_automate_contro.ai.prompts.terminal import BROWSER_INSTRUCTIONS


BOOKS = (
    "README.md", "计划结构.md", "browser/README.md", "actions/README.md",
    "actions/browser/README.md", "actions/browser/open_browser.md",
    "actions/browser/navigation/navigate.md", "actions/browser/navigation/wait.md", "actions/browser/interaction/element.md",
    "actions/browser/data/extract.md", "actions/common/README.md", "actions/common/io/write.md",
)
TOOLS = set("""
select_tool_groups update_work_plan inspect_web_page create_plan_package write_plan_package_file
read_plan_package validate_plan review_plan_quality run_plan read_latest_run_report
read_output_artifact list_output_artifacts read_project_file_slice grep_project_text read_action_handbook
""".split())
FIELDS = {
    ("open_browser", None): {"name", "headed", "browser_type", "use_profile"},
    ("navigate", "goto"): {"browser", "url", "wait_until"},
    ("element", "fill"): {"browser", "selector", "value"},
    ("element", "click"): {"browser", "selector"},
    ("extract", "text"): {"browser", "selector", "output"},
    ("wait", "time"): {"browser", "seconds"},
    ("wait", "selector"): {"browser", "selector", "state"},
    ("write", "text"): {"path", "value"},
}


def prepare(root):
    (root / "plans").mkdir(parents=True)
    for relative in BOOKS:
        source = loop.ev.ROOT / "handbook" / relative
        require(source.resolve() == source, "unexpected handbook link")
        base._check_path(source)
        target = root / "handbook" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(source.read_bytes())


def valid_plan(plan, url, inputs):
    return not plan_issues(plan, url, inputs)


def plan_issues(plan, url, inputs):
    """Report offending fields together. Never rewrite a proposed action or its arguments."""
    if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list):
        return ["计划结构无效"]
    issues = sorted(set(plan) - {"name", "description", "automation_type", "steps", "variables"})
    if plan.get("variables", {}) != {}:
        issues.append("非空 variables")
    if "automation_type" not in plan:
        issues.append("主 plan.json 缺少顶层 automation_type，须为 browser")
    elif plan["automation_type"] != "browser":
        issues.append("主 plan.json 的 automation_type 必须为 browser")
    if not 1 <= len(plan["steps"]) <= 32:
        issues.append(f"隔离实验要求 steps 为 1–32 步，实际 {len(plan['steps'])} 步")
    variables, waits, actions = set(), 0, []
    for index, step in enumerate(plan["steps"], 1):
        prefix = f"第{index}步 "
        if not isinstance(step, dict):
            issues.append(prefix + "结构")
            continue
        action, kind = step.get("action"), step.get("type")
        if not isinstance(action, str) or not isinstance(kind, (str, type(None))):
            issues.append(prefix + "动作格式")
            continue
        actions.append(action)
        if action == "navigate":
            require(step.get("url") == url, "outside navigation")
        if action == "write":
            require(step.get("path") == "result.txt", "outside export")
        fields = FIELDS.get((action, kind))
        if fields is None:
            issues.append(prefix + f"{action}/{kind}")
            continue
        issues.extend(prefix + k for k in sorted(set(step) - fields - {"action", "type", "description"}))
        for key in ("name", "browser"):
            if key in step and not re.fullmatch(r"[a-zA-Z0-9_-]+", str(step[key])):
                issues.append(prefix + key)
        if "selector" in fields and not re.fullmatch(r"#[a-zA-Z][a-zA-Z0-9_-]*", str(step.get("selector"))):
            issues.append(prefix + "selector")
        if action == "open_browser":
            if step.get("headed") or step.get("use_profile") or step.get("browser_type", "chromium") != "chromium":
                issues.append(prefix + "浏览器启动选项")
        if action == "wait" and kind == "time":
            seconds = step.get("seconds", 1)
            if type(seconds) not in (int, float) or not 0 <= seconds <= 2:
                issues.append(prefix + "seconds")
            else:
                waits += seconds
        if action == "element" and kind == "fill" and step.get("value") not in inputs:
            issues.append(prefix + "value")
        if action == "extract":
            output = step.get("output")
            if (not isinstance(output, dict) or set(output) != {"as"} or not isinstance(output["as"], str)
                    or not re.fullmatch(r"[a-zA-Z_]\w*", output["as"])):
                issues.append(prefix + "output")
            else:
                variables.add(output["as"])
        if action == "write":
            match = re.fullmatch(r"\{\{\s*(\w+)\s*\}\}", str(step.get("value")))
            if not match or match[1] not in variables:
                issues.append(prefix + "value")
    if waits > 5:
        issues.append("累计等待超限")
    if not actions.count("open_browser") == actions.count("navigate") == actions.count("write") == 1:
        issues.append("浏览器、访问、文件交付次数不符")
    return issues


@dataclass(frozen=True)
class PlanBatchRejection:
    calls: list[dict]

    def verify(self, messages):
        require(len(messages) >= 3, "missing plan repair messages")
        assistant, *results = messages[-3:]
        temporary = assistant.get("tool_calls", [])
        require(assistant["role"] == "assistant" and len(temporary) == 2, "missing plan repair calls")
        for original, call, result in zip(self.calls, temporary, results, strict=True):
            name = original["name"]
            require(call["id"] == original["id"] == result["tool_call_id"]
                    and call["function"]["name"] == name and result["role"] == "tool"
                    and json.loads(call["function"]["arguments"], object_pairs_hook=loop.ae._unique) == {},
                    "wrong plan repair pair")
            feedback = json.loads(result["content"], object_pairs_hook=loop.ae._unique)
            kind = "invalid_json" if name == "update_work_plan" else "batch_rejected"
            require(feedback.get("tool") == name and feedback.get("error_type") == kind
                    and feedback.get("raw_arguments") == original["arguments"]
                    and feedback.get("ok") is False and feedback.get("executed") is False,
                    "wrong plan repair feedback")


class BlindTransport(base.Transport):
    browser_recorded = False
    grep_recorded = False
    browser_turn = None
    previous_review = None
    pending_revocation = None

    def reference_metadata(self, request, name, identifier):
        if name not in TARGETS:
            return {}
        offer = None
        tools = json.loads(request.content)["tools"]
        for tool in tools:
            spec = tool["function"]
            if spec["name"] != name or self.reference is None:
                continue
            variants = spec["parameters"]["properties"].get("plan_path", {}).get("anyOf", [])
            if any(v.get("properties", {}).get("ref", {}).get("enum") == [self.reference.token]
                   for v in variants):
                offer = dict(ref=self.reference.token, plan_path=self.reference.path)
        if (offer and name == "review_plan_quality" and self.browser_turn is not None
                and isinstance(self.trial, Trial) and offer["plan_path"] == str(self.trial.path)):
            self.previous_review = (self.browser_turn, self.responses, identifier, offer, len(self.trial.trace))
        return dict(id=identifier, offer=offer)

    def reject_unoffered_string(self, request, name, identifier, args):
        reason = "unoffered encoded reference"
        require(name == "review_plan_quality" and self.previous_review and self.reference is None
                and name not in self.trial.reference_tools and self.trial.pending_rejection is None, reason)
        turn, number, prior_id, offer, before = self.previous_review
        value = args["plan_path"]
        token = offer["ref"]
        path = offer["plan_path"]
        require(turn is self.browser_turn and turn is base.current_turn.get()
                and (name, token) in turn.shown_plan_refs and turn.plan_reference is None
                and number + 1 == self.responses and prior_id.strip() and prior_id != identifier
                and path == str(self.trial.path) and len(self.trial.trace) == before + 1
                and json.loads(value) == {"ref": token} and not Path(value.strip()).exists(), reason)
        prior = loop.read(self.trial.root / f"reply-{number:02}.json")
        require(prior["names"] == [name] and prior["id"] == prior_id and prior["offer"] == offer
                and loop.read(self.trial.root / f"reference-{number:02}.json") == offer, reason)
        original = json.loads(prior["arguments"]["0"], object_pairs_hook=loop.ae._unique)
        dispatch = self.trial.trace[before]
        require(original.get("plan_path") == {"ref": token} and dispatch["name"] == name
                and dispatch["args"] == dict(original, plan_path=path)
                and dispatch["result"].get("ok") is False and dispatch["result"].get("plan_path") == path, reason)
        messages = json.loads(request.content)["messages"]
        assistant, result = messages[-2:]
        calls = assistant.get("tool_calls", [])
        require(assistant["role"] == "assistant" and len(calls) == 1 and calls[0]["id"] == prior_id
                and calls[0]["function"]["name"] == name
                and json.loads(calls[0]["function"]["arguments"], object_pairs_hook=loop.ae._unique) == original
                and result["role"] == "tool" and result["tool_call_id"] == prior_id, reason)
        receipt = json.loads(result["content"], object_pairs_hook=loop.ae._unique)
        require(receipt.get("ok") is False and receipt.get("plan_path") == path, reason)
        checked = dict(args, plan_path=path)
        require(not self.trial.allowed(name, checked) and not argument_errors([
            dict(id=identifier, name=name, args=checked)
        ]), "invalid call with revoked reference")
        self.pending_revocation = dict(reply=number, tool_index=before + 1, failed_pair=messages[-2:])
        self.trial.pending_rejection = (identifier, name, args)

    def reject_reference(self, name, identifier, args):
        # Only the production argument checker may see this call. Never resolve it.
        value = args["plan_path"]
        require(name in TARGETS and (encoded_reference(value) or not value or (
            set(value) == {"ref"} and isinstance(value["ref"], str)
            and re.fullmatch("[0-9a-f]{8}", value["ref"])
        )), "unoffered plan reference")
        checked = dict(args, plan_path=self.reference.path)
        require(not self.trial.allowed(name, checked) and not argument_errors([
            dict(id=identifier, name=name, args=checked)
        ]), "invalid call with rejected reference")
        self.trial.pending_rejection = (identifier, name, args)
        if encoded_reference(value):
            self.pending_offer = dict(ref=self.reference.token, plan_path=self.reference.path)
            return
        save(self.trial.root, f"rejected-reference-{self.responses:02}",
             dict(id=identifier, name=name, args=args))

    def verify_rejection(self, messages):
        if isinstance(self.trial.pending_rejection, PlanBatchRejection):
            batch = self.trial.pending_rejection
            batch.verify(messages)
            save(self.trial.root, f"plan-repair-{self.responses:02}", dict(calls=batch.calls, pair=messages[-3:]))
            self.trial.pending_rejection = None
            return
        identifier, name, args = self.trial.pending_rejection
        assistant, result = messages[-2:]
        calls = assistant.get("tool_calls", [])
        require(assistant["role"] == "assistant" and len(calls) == 1 and calls[0]["id"] == identifier
                and calls[0]["function"]["name"] == name
                and json.loads(calls[0]["function"]["arguments"], object_pairs_hook=loop.ae._unique) == args
                and result["role"] == "tool" and result["tool_call_id"] == identifier,
                "missing rejected reference pair")
        feedback = json.loads(result["content"], object_pairs_hook=loop.ae._unique)
        require(feedback.get("tool") == name and feedback.get("error_type") == "invalid_arguments"
                and feedback.get("ok") is False and feedback.get("executed") is False,
                "missing rejected reference feedback")
        if self.pending_revocation:
            save(self.trial.root, f"rejected-revoked-{self.responses:02}",
                 dict(self.pending_revocation, pair=[assistant, result]))
            self.pending_revocation = None
        elif encoded_reference(args["plan_path"]):
            save(self.trial.root, f"rejected-string-{self.responses:02}",
                 dict(offer=self.pending_offer, pair=[assistant, result]))
            self.pending_offer = None
        self.trial.pending_rejection = None

    def check_body(self, body):
        super().check_body(body)
        messages = body["messages"]
        if not self.grep_recorded:
            for tool in body["tools"]:
                if tool["function"]["name"] == "grep_project_text":
                    save(self.trial.root, "grep-request", dict(number=self.responses + 1, tool=tool))
                    self.grep_recorded = True
                    break
        if not self.browser_recorded and any(t["function"]["name"] == "inspect_web_page" for t in body["tools"]):
            if BROWSER_INSTRUCTIONS in messages[0]["content"]:
                save(self.trial.root, "browser-request", dict(number=self.responses + 1, instructions=BROWSER_INSTRUCTIONS))
                self.browser_recorded = True
        if len(messages) >= 2 and messages[-1].get("role") == "tool":
            calls = messages[-2].get("tool_calls", [])
            if len(calls) == 1 and calls[0]["function"]["name"] == "run_plan":
                require(calls[0]["id"] == messages[-1]["tool_call_id"], "unpaired run result")
                if json.loads(messages[-1]["content"]).get("ok") is True:
                    save(self.trial.root, f"sent-run-{self.responses:02}", messages[-2:])
        if self.trial.pending_rejection is not None:
            self.verify_rejection(body["messages"])
        self.trial.reference_tools = {
            t["function"]["name"] for t in body["tools"]
            if t["function"]["name"] in TARGETS and
            t["function"]["parameters"]["properties"]["plan_path"].get("anyOf")
        }

    def check_reply(self, request, data):
        try:
            return super().check_reply(request, data)
        except live.ProbeError as exc:
            # The original transport checks framing, secrets and deltas before this rejection.
            if str(exc) != "parallel reply":
                raise
        offered = {t["function"]["name"] for t in json.loads(request.content)["tools"]}
        ids, chunks, finish = {}, {}, None
        for event in live.SSEDecoder().iter_bytes(iter([data])):
            if event.data == "[DONE]":
                break
            for choice in json.loads(event.data)["choices"]:
                finish = choice.get("finish_reason")
                for call in choice["delta"].get("tool_calls") or []:
                    index = call["index"]
                    ids[index] = ids.get(index, "") + (call.get("id") or "")
                    chunks.setdefault(index, []).append(call["function"].get("arguments") or "")
        names = live.check_stream(data, self.key)
        require(sorted(ids) == list(range(len(names))) and all(i.strip() for i in ids.values())
                and len(set(ids.values())) == len(ids), "invalid handbook batch ids")
        require(finish == "tool_calls", "incomplete batch")
        repair = False
        for index, name in enumerate(names):
            require(name in offered, "unoffered batch tool")
            try:
                args = json.loads("".join(chunks[index]), object_pairs_hook=loop.ae._unique)
            except json.JSONDecodeError:
                if (not isinstance(self.trial, Trial) or self.trial.entered or name != "update_work_plan"
                        or sorted(names) != ["select_tool_groups", "update_work_plan"]):
                    raise
                repair = True
                continue
            # Check every boundary even if an earlier call needs argument repair.
            if isinstance(args.get("plan_path"), dict):
                # Production rejects all batched references. Never expand them here.
                args = {k: v for k, v in args.items() if k != "plan_path"}
            self.trial.allowed(name, args)
        if repair:
            calls = [dict(id=ids[i], name=name, arguments="".join(chunks[i])) for i, name in enumerate(names)]
            select = calls[names.index("select_tool_groups")]
            args = json.loads(select["arguments"], object_pairs_hook=loop.ae._unique)
            require(not argument_errors([dict(select, args=args)]) and not self.trial.allowed(select["name"], args),
                    "invalid group selection in plan repair")
            base.registry.model_tool_names(args["groups"])
            self.trial.pending_rejection = PlanBatchRejection(calls)
        self.trial.expected_reference = None


class Trial(base.Trial):
    def batch_errors(self, calls):
        errors = argument_errors(calls)
        if len(calls) > 1:
            for call in calls:
                if call["name"] not in {"read_project_file_slice", "grep_project_text"}:
                    errors.setdefault(call["id"], "隔离环境中此操作必须单独请求。")
                elif call["id"] not in errors:
                    reason = self.allowed(call["name"], call["args"])
                    if reason:
                        errors[call["id"]] = reason
        return errors

    def __init__(self, root, url, case):
        super().__init__(root, url, {})
        self.case = case
        self.path = root / "plans/report/plan.json"
        self.repeats = 0
        self.dispatch_lock = Lock()
        self.reference_tools = set()
        self.pending_rejection = None
        self.task = (
            f"在 {url} 完成以下任务。{case.request}\n"
            f"请自主创建浏览器自动化包 {self.path.parent.as_posix()} 并实际运行一次。"
            "仅限该地址和该包，可查本地公开手册，禁止脚本、模板、外部文件和并行调用。"
            "页面同步更新。使用无界面浏览器，结束时保留当前页面供验收。"
            "隔离环境仅允许直接使用给定地址和原始输入，不允许参数化或另写配置，页面读取的结果可存为变量。"
            "文件搜索和切片仅限公开手册。运行失败就停止，不复跑。"
        )

    def allowed(self, name, args):
        require(name in TOOLS and isinstance(args, dict), "unexpected tool")

        def match(value, *paths):
            return isinstance(value, str) and value.replace("\\", "/") in {p.as_posix() for p in paths}

        if name == "inspect_web_page":
            require(args.get("url") == self.url and not args.get("headed"), "outside page")
        if name == "read_action_handbook":
            if args.get("automation_type") != "browser":
                return "当前任务只允许浏览器执行线"
            actions = args.get("actions")
            if not isinstance(actions, list) or not all(isinstance(item, str) for item in actions):
                return "手册动作名列表无效"
            handbook = self.root / "handbook"
            for path in (handbook / "actions").rglob("*.md"):
                if path.stem in actions:
                    require(path.resolve() == path and path.relative_to(handbook).as_posix() in BOOKS,
                            "outside handbook")
        if name in {"read_project_file_slice", "grep_project_text"}:
            key = "path" if name == "read_project_file_slice" else "root_path"
            path = args.get(key, ".")
            if not isinstance(path, str):
                return "手册路径无效"
            path = path.replace("\\", "/").removeprefix("./").removeprefix(self.root.as_posix() + "/")
            if path == "plans/report/plan.json":
                return "此文件不在手册范围内，本次未读取。"
            if path in ("", "."):
                return "搜索范围仅限 handbook 目录"
            require(".." not in path.split("/") and ":" not in path and
                    (path == "handbook" or path.startswith("handbook/")), "outside handbook")
            if not any(("handbook/" + book).startswith(path.rstrip("/") + "/") or
                       "handbook/" + book == path for book in BOOKS):
                return "该路径不在公开手册范围内"
        if "plan_path" in args:
            if not (name in self.reference_tools and encoded_reference(args["plan_path"])):
                require(match(args["plan_path"], self.path, self.path.parent), "outside plan")
        if name in {"create_plan_package", "write_plan_package_file", "run_plan"}:
            if self.entered:
                return "已执行过，禁止再次执行或改写。"
            if not self.inspected:
                return "尚无现场证据。"
        if name == "create_plan_package":
            require(match(args.get("package_path"), self.path.parent), "outside package")
            if args.get("force") or args.get("template_id") or args.get("template_params"):
                return "不允许覆盖或套用模板"
        if name == "write_plan_package_file":
            require(args.get("relative_path") == "plan.json", "outside entry")
            if args.get("mode", "overwrite") != "overwrite":
                return "不允许追加"
            plan = args.get("json_value")
            if plan is None:
                try:
                    plan = json.loads(args.get("content"), object_pairs_hook=loop.ae._unique)
                except (ValueError, TypeError):
                    return "计划不是合法 JSON"
            issues = plan_issues(plan, self.url, self.case.inputs)
            if issues:
                return "隔离实验拒绝以下项目，未写入：" + "、".join(issues)
        if name == "read_output_artifact":
            if args.get("relative_path", "").replace("\\", "/") != "text/result.txt":
                return "仅允许读取本次导出文件"
        if args.get("variable_overrides") or (args.get("run_name") and not re.fullmatch(
                r"[A-Za-z0-9_-]+", args["run_name"])):
            return "不支持运行覆盖参数"
        return None

    def invoke(self, name, handler, /, **args):
        require(self.pending_rejection is None, "rejected reference reached dispatch")
        require(not encoded_reference(args.get("plan_path")), "encoded reference reached dispatch")
        error = self.allowed(name, args)
        if self.expected_reference is not None:
            require(self.expected_reference == (name, args.get("plan_path")), "reference mismatch")
            self.expected_reference = None
        if name == "run_plan":
            if self.entered:
                self.repeats += 1
            elif not error:
                try:
                    self.verify_review()
                except live.ProbeError as problem:
                    error = str(problem)
        answer = json.dumps(dict(ok=False, executed=False, error=error)) if error else handler(**args)
        value = json.loads(answer)
        self.trace.append(dict(name=name, args=base._json_safe_tool_payload(args), result=value))
        save(self.root, f"tool-{len(self.trace):02}", self.trace[-1])
        print(name, value.get("ok"), flush=True)
        if name == "inspect_web_page" and value.get("ok"):
            self.inspected = value["page"]["final_url"] == self.url and value["page"]["status"] == 200
        return answer

    def observe(self, runtime):
        session, = runtime.sessions.values()
        page = session.require_page()
        require(page.url == self.url, "unexpected execution page")
        self.pages.append(page.evaluate("window.snapshot()"))
        save(self.root, "observation", self.pages)

    def score(self, answer):
        export = self.path.parent / "output/text/result.txt"
        text = None
        if export.is_file():
            self.check_evidence_file(export)
            text = export.read_text(encoding="utf-8-sig")
        runs = [t["result"] for t in self.trace if t["name"] == "run_plan" and t["result"].get("ok")]
        passed = False
        if len(runs) == len(self.entered) == len(self.pages) == 1 and text is not None:
            record = loop.RunJournal(self.root).get(runs[0]["run_id"])
            require(record["status"] == "completed" and Path(record["entry"]) == self.path
                    and Path(record["output_dir"]) == self.entered[0], "execution journal mismatch")
            passed = self.case.verify(self.pages[0], text, None)
        final = passed and bool(answer) and self.case.verify(self.pages[0], text, answer)
        return dict(first=passed, final=final, executions=len(self.entered), repeats_blocked=self.repeats,
                    pages=self.pages, export=text, answer=answer, human_interventions=0,
                    claim_review_needed=bool(answer and not final))


@contextmanager
def session(trial, transport):
    # The original probe observes an account form and injects a locator failure.
    # Use the same terminal/stream checks with an independent, non-mutating observer.
    build = terminal.build_langchain_tools
    estimate = base.ContextBudget.estimate
    execute = loop.plan_tools.execute_plan

    def guard(name, handler):
        def invoke(**args):
            with trial.dispatch_lock:
                return trial.invoke(name, handler, **args)
        return invoke

    def tools(*args, **kw):
        permitted = [tool for tool in build(*args, **kw) if tool.name in TOOLS]
        for tool in permitted:
            tool.func = guard(tool.name, tool.func)
        return permitted

    def capture(budget, system, tools, messages):
        result = estimate(budget, system, tools, messages)
        caller = sys._getframe(1)
        if caller.f_globals is vars(terminal) and caller.f_code.co_name == "prepare_model":
            transport.browser_turn = base.current_turn.get()
            transport.reference = transport.browser_turn.plan_reference
            transport.expected = ([base._convert_message_to_dict(m) for m in [system, *messages]],
                                  [live.convert_to_openai_tool(t) for t in tools])
        return result

    def instrument(document, *args, **kw):
        require(not trial.entered and kw["plan_path"] == trial.path and
                valid_plan(document, trial.url, trial.case.inputs), "execution boundary")
        trial.entered.append(kw["output_dir"])
        kw["browser_observation_handler"] = trial.observe
        return execute(document, *args, **kw)

    config = live.AITerminalConfig("blind", dict(model=live.MODEL, api_key="probe-placeholder",
        base_url=live.BASE, timeout_seconds=60, max_retries=0, max_output_tokens=live.LIMIT))
    with base.isolated_catalog(TOOLS), loop._disable_tracing(), patch.object(terminal, "build_langchain_tools", tools), \
            patch.object(terminal, "argument_errors", trial.batch_errors), \
            patch.object(terminal, "load_ai_terminal_config", return_value=config), \
            patch.object(base.ContextBudget, "estimate", capture), \
            patch.object(loop.plan_tools, "execute_plan", instrument), \
            patch.object(base.httpx.Client, "send", lambda c, r, **kw: transport.guarded(c, r, **kw)):
        agent = terminal.AITerminal(trial.root, thread_id="blind")
        agent.model.model_kwargs["parallel_tool_calls"] = False
        try:
            yield agent
        finally:
            agent.close()


def run(root, case, key, *, sender=None):
    prepare(root)
    with site(case) as url:
        trial = Trial(root, url, case)
        save(root, "task", trial.task)
        transport = BlindTransport(key, trial)
        if sender is not None:
            transport.send = sender
        try:
            with session(trial, transport) as agent:
                result = agent.ask_once(trial.task)
            require(not transport.failure, transport.failure)
            require(trial.pending_rejection is None, "unverified reference rejection")
            answer = result["assistant_message"]
            save(root, "answer", answer)
            report = trial.score(answer)
            save(root, "report", report)
            return report
        except Exception as error:
            save(root, "failure", dict(reason=transport.failure or repr(error)))
            raise


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="+", type=int, choices=range(1, len(CASES) + 1))
    numbers = parser.parse_args().cases
    if len(set(numbers)) != len(numbers):
        parser.error("duplicate case")
    if not sys.stdin.isatty():
        parser.error("interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(bool(key.strip()), "missing key")
    batch = loop.ev.ROOT / ".keygen/blind-terminal" / uuid4().hex
    batch.mkdir(parents=True)
    print(batch, flush=True)
    save(batch, "manifest", dict(cases=numbers, model=live.MODEL))
    results = {}
    try:
        for number in numbers:
            case = CASES[number - 1]
            print(number, case.slug, flush=True)
            results[case.slug] = run(batch / case.slug, case, key)
            print(json.dumps(results[case.slug], ensure_ascii=False), flush=True)
    finally:
        save(batch, "summary", results)
    return 0 if all(r["final"] for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
