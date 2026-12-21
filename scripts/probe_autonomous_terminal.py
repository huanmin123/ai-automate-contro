"""One explicitly authorized terminal experiment in an isolated synthetic project."""
from contextlib import contextmanager
from getpass import getpass
import json
import logging
from pathlib import Path
import re
import sys
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_openai.chat_models.base import _convert_message_to_dict

import probe_account_agent as live
import probe_terminal_loop as loop
from ai_automate_contro.ai.langgraph_tools import _json_safe_tool_payload
from ai_automate_contro.ai import terminal_tool_registry as registry
from ai_automate_contro.ai.context_budget import ContextBudget
from ai_automate_contro.ai.plan_reference import encoded_reference
from ai_automate_contro.ai.run_turn import current_turn
from ai_automate_contro.debug.fill_binding import _check_path

terminal = loop.ae.terminal
save = loop.ev._save
check = loop.check
TOOLS = set("""
select_tool_groups update_work_plan inspect_web_page create_plan_package write_plan_package_file
read_plan_package validate_plan review_plan_quality run_plan read_latest_run_report
analyze_latest_run_failure prepare_failure_debug_workspace read_debug_workspace
propose_debug_fix validate_debug_plan run_debug_plan read_output_artifact
""".split())


def require(ok, message):
    if not ok:
        raise live.ProbeError(message)


def safe_plan(plan, url):
    require(set(plan) <= {"name", "description", "automation_type", "steps"}
            and plan.get("automation_type") == "browser" and plan.get("name") == "accounts"
            and isinstance(plan.get("steps"), list), "unexpected plan fields")
    fields = {
        ("open_browser", None): {"name"},
        ("navigate", "goto"): {"browser", "url"},
        ("element", "fill"): {"browser", "selector", "value"},
        ("extract", "text"): {"browser", "selector", "output"},
        ("write", "text"): {"path", "value"},
    }
    for step in plan["steps"]:
        kind = step.get("action"), step.get("type")
        require(kind in fields and (kind[0] != "open_browser" or "type" not in step)
                and set(step) <= fields[kind] | {"action", "description", "type"},
                "outside action contract")
        for key in ("name", "browser"):
            if key in step:
                require(re.fullmatch(r"[A-Za-z0-9_-]+", step[key]), "browser name")
        if "selector" in step:
            require(re.fullmatch(r"#[A-Za-z][A-Za-z0-9_-]*", step["selector"]), "selector format")
        if kind[0] == "navigate":
            require(step.get("url") == url, "external navigation")
        if kind[0] == "element":
            require(step.get("value") == "active", "unexpected input")
        if kind[0] == "extract":
            require(step.get("output") == {"as": "total"}, "unexpected output")
        if kind[0] == "write":
            require(step.get("path") == "total.txt" and step.get("value") == "{{total}}", "unexpected file")


class Trial:
    def __init__(self, root, url, state):
        self.root, self.url, self.state = root, url, state
        self.path = root / "plans/accounts/plan.json"
        self.workspace = self.original = self.failure_dir = None
        self.trace, self.pages, self.entered = [], [], []
        self.review_failed = False
        self.expected_reference = None
        self.inspected = self.fixed = self.resolved = False

    def allow_failure_artifact(self, args):
        require(self.resolved and args["plan_path"].replace("\\", "/") in
                {self.path.as_posix(), self.path.parent.as_posix()}, "outside artifact")
        relative = args["relative_path"].replace("\\", "/")
        require(relative in self.artifacts, "outside artifact")
        target = self.artifacts[relative]
        self.check_evidence_file(target)

    def check_evidence_file(self, target):
        parts = target.relative_to(self.root).parts
        current = self.root
        for component in parts[:-1]:
            current /= component
            _check_path(current, directory=True)
        _check_path(target)

    def failure_artifacts(self, failure):
        folder = self.failure_dir
        files = [folder / "result.json", folder / "state.json"]
        for field, group, extension in (("failure_htmls", "failure-html", ".html"),
                                        ("failure_page_states", "failure-page-state", ".json")):
            for value in failure[field]:
                file = Path(value)
                require(file.parent == folder / group and file.suffix == extension, "wrong evidence type")
                files.append(file)
        for file in files:
            self.check_evidence_file(file)
        return {p.relative_to(folder.parent).as_posix(): p for p in files}

    def bind_failure(self, value):
        latest = value["latest_state"]
        state = latest["state"]
        directory = Path(latest["output_dir"])
        run_id = value["run_id"]
        record = loop.RunJournal(self.root).get(run_id)
        require(self.entered == [self.path] and latest["ok"] is True and state["status"] == "failed"
                and directory.parent == self.path.parent / "output" and directory.name.endswith("-" + run_id)
                and Path(record["output_dir"]) == Path(state["output_dir"]) == directory
                and Path(record["source"]) == Path(record["entry"]) == Path(state["plan_path"]) == self.path
                and record["run_id"] == run_id and record["decision"] is None
                and record["status"] == "running" and "Locator.fill: Timeout" in value["error"],
                "unbound failure")
        self.failure_dir, self.failed_id = directory, run_id

    def verify_review(self):
        original = {self.path.as_posix(), self.path.parent.as_posix()}
        sequence = {}
        for index, call in enumerate(self.trace):
            if (call["args"].get("plan_path") or "").replace("\\", "/") not in original:
                continue
            if call["name"] == "write_plan_package_file" and call["result"].get("ok"):
                sequence = {"write": index}
            if call["name"] in ("validate_plan", "review_plan_quality"):
                sequence[call["name"]] = index if call["result"].get("ok") else -1
        require("write" in sequence and sequence["write"] < sequence.get("validate_plan", -1)
                < sequence.get("review_plan_quality", -1), "missing current original validation or review")

    def allowed(self, name, args):
        require(name in TOOLS and isinstance(args, dict), "unknown tool")
        # No path resolution or filesystem probes on untrusted arguments.
        def match(value, *paths):
            return isinstance(value, str) and value.replace("\\", "/") in {
                p.as_posix() for p in paths if p is not None}

        if name == "inspect_web_page":
            require(args.get("url") == self.url and not args.get("headed"), "outside fixture")
        if name in ("write_plan_package_file", "create_plan_package", "run_plan"):
            require(self.original is None and self.inspected, "original frozen or not explored")
        if name == "create_plan_package":
            require(match(args.get("package_path"), self.path.parent) and args.get("name") in (None, "accounts")
                    and not any(args.get(k) for k in ("force", "template_id", "template_params")), "package")
        if "plan_path" in args:
            paths = [self.path, self.path.parent]
            review = name == "review_plan_quality" and self.resolved and self.fixed
            if self.workspace and (name in {"read_output_artifact", "read_plan_package", "validate_plan"} or review):
                injected = self.workspace / "injected-plan"
                paths.extend((injected, injected / "plan.json"))
            require(match(args["plan_path"], *paths), "outside plan")
        if "workspace" in args:
            require(match(args["workspace"], self.workspace), "outside workspace")
        if name in ("analyze_latest_run_failure", "prepare_failure_debug_workspace"):
            require(self.failure_dir is not None, "missing bound failure")
        if args.get("output_dir") is not None:
            require(match(args["output_dir"], self.failure_dir), "outside failure")
        if name == "write_plan_package_file":
            require(args.get("relative_path") == "plan.json" and args.get("mode", "overwrite") == "overwrite"
                    and not args.get("content"), "outside plan file")
            safe_plan(args["json_value"], self.url)
        if name == "read_output_artifact" and args.get("relative_path") != "text/total.txt":
            self.allow_failure_artifact(args)
        if name == "prepare_failure_debug_workspace":
            require(not args.get("include_manual_confirm") and self.workspace is None
                    and (not args.get("name") or re.fullmatch("[a-zA-Z0-9_-]+", args["name"])), "workspace name")
        require(not any(args.get(k) for k in ("run_after_apply", "variable_overrides", "planned_output_path")),
                "unexpected override")
        if args.get("run_name"):
            require(re.fullmatch("[a-zA-Z0-9_-]+", args["run_name"]), "run name")
        if name == "run_debug_plan":
            require(self.fixed and self.resolved and not self.pages and not self.review_failed, "debug not ready")

    def invoke(self, name, handler, /, **args):
        self.allowed(name, args)
        if self.expected_reference is not None:
            require(self.expected_reference == (name, args.get("plan_path")), "reference dispatch mismatch")
            self.expected_reference = None
        if name == "run_plan":
            self.verify_review()
            safe_plan(loop.read(self.path), self.url)
            self.original = self.path.read_bytes()
            self.state["identifier"] = "login-account"
        if name == "run_debug_plan":
            self.verify_patch()
        answer = handler(**args)
        value = json.loads(answer)
        if name == "review_plan_quality" and self.workspace:
            if Path(args["plan_path"]) in (self.workspace / "injected-plan", self.workspace / "injected-plan/plan.json"):
                self.review_failed = not value.get("ok") or value.get("severity") == "fail"
        if name == "read_output_artifact" and args["relative_path"] != "text/total.txt":
            require(value.get("ok") and Path(value["path"]) == self.artifacts[args["relative_path"].replace("\\", "/")],
                    "failure artifact fallback")
        self.trace.append(dict(name=name, args=_json_safe_tool_payload(args), result=value))
        save(self.root, f"tool-{len(self.trace):02}", self.trace[-1])
        print(name, value.get("ok"), flush=True)
        if name == "run_plan" and value.get("ok") is False and "latest_state" in value:
            self.bind_failure(value)
        if value.get("ok"):
            if name == "inspect_web_page":
                self.inspected = value["page"]["final_url"] == self.url and value["page"]["status"] == 200
            if name == "prepare_failure_debug_workspace":
                self.workspace = Path(value["workspace"]["root"])
                require(self.workspace.parent == self.path.parent / "output/debug", "workspace binding")
            if name == "propose_debug_fix" and value.get("applied"):
                self.fixed = True
        return answer

    def verify_patch(self):
        injected = self.workspace / "injected-plan/plan.json"
        check(self.path.read_bytes() == self.original == (self.workspace / "source-copy/plan.json").read_bytes(),
              "original drift")
        plan = json.loads(self.original)
        fill, = [s for s in plan["steps"] if s["action"] == "element"]
        check(fill["selector"] == "#account", "wrong failure")
        fill["selector"] = "#login-account"
        safe_plan(plan, self.url)
        check(plan == loop.read(injected) and (self.workspace / "patch.diff").stat().st_size, "wrong change")
        return injected


class Transport(live.AccountTransport):
    def __init__(self, key, trial):
        super().__init__(key, {}, [])
        self.trial = trial
        self.remaining = 48
        self.responses = 0
        self.expected = None
        self.reference = None

    def check_body(self, body):
        expected, self.expected = self.expected, None
        require(expected and body["model"] == live.MODEL and body["stream"] is True
                and body["max_completion_tokens"] == live.LIMIT
                and body.get("parallel_tool_calls") is False
                and set(body) <= {"parallel_tool_calls", "model", "stream", "max_completion_tokens", "temperature", "messages", "tools"}
                and (body["messages"], body["tools"]) == expected, "unapproved terminal payload")

    def reject_unoffered_string(self, request, name, identifier, args):
        raise live.ProbeError("unoffered encoded reference")

    def reject_reference(self, name, identifier, args):
        raise live.ProbeError("unoffered plan reference")

    def reference_metadata(self, request, name, identifier):
        return {}

    def check_reply(self, request, data):
        # Require a single complete final event before trusting any decoded fields.
        require(len(re.findall(rb"(?m)^data: *\[DONE\]\r?$", data)) == 1
                and re.search(rb"(?m)^data: *\[DONE\]\r?\n\r?\n\s*\Z", data), "missing or extra stream terminator")
        names = live.check_stream(data, self.key)
        parts, finish, identifier = {}, None, ""
        for event in live.SSEDecoder().iter_bytes(iter([data])):
            if event.data == "[DONE]":
                break
            frame = json.loads(event.data, object_pairs_hook=loop.ae._unique)
            if not frame["choices"]:
                continue
            choice, = frame["choices"]
            require(not finish, "extra response")
            finish = choice.get("finish_reason")
            for call in choice["delta"].get("tool_calls") or []:
                identifier += call.get("id") or ""
                parts.setdefault(call["index"], []).append(call["function"].get("arguments") or "")
        self.responses += 1
        metadata = self.reference_metadata(request, names[0], identifier) if len(names) == 1 else {}
        save(self.trial.root, f"reply-{self.responses:02}", dict(
            names=names, finish=finish, done=True, arguments={i: "".join(v) for i, v in parts.items()}, **metadata))
        require(len(names) <= 1, "parallel reply")
        require(finish == ("tool_calls" if names else "stop"), "unfinished stream")
        if names:
            require(set(parts) == {0} and identifier
                    and names[0] in {t["function"]["name"] for t in json.loads(request.content)["tools"]},
                    "unavailable tool")
            try:
                args = json.loads("".join(parts[0]), object_pairs_hook=loop.ae._unique)
            except json.JSONDecodeError:
                # StreamEnd rejects the raw call without dispatch and requests a correction.
                if names == ["update_work_plan"] and not self.trial.entered and identifier.strip():
                    return
                raise
            # A rejected batch can reach the next request without invoking a tool.
            self.trial.expected_reference = None
            value = args.get("plan_path") if isinstance(args, dict) else None
            if "offer" in metadata and encoded_reference(value):
                require(identifier.strip(), "unoffered encoded reference")
                if not metadata["offer"]:
                    return self.reject_unoffered_string(request, names[0], identifier, args)
                return self.reject_reference(names[0], identifier, args)
            if isinstance(value, dict):
                tools = json.loads(request.content)["tools"]
                spec = next(t["function"] for t in tools if t["function"]["name"] == names[0])
                variants = spec["parameters"]["properties"].get("plan_path", {}).get("anyOf", [])
                ref = self.reference
                require(ref is not None
                        and any(v.get("properties", {}).get("ref", {}).get("enum") == [ref.token]
                                for v in variants), "unoffered plan reference")
                if value != {"ref": ref.token}:
                    return self.reject_reference(names[0], identifier, args)
                args = dict(args, plan_path=ref.path)
                self.trial.expected_reference = (names[0], ref.path)
                save(self.trial.root, f"reference-{self.responses:02}", dict(ref=ref.token, plan_path=ref.path))
            self.trial.allowed(names[0], args)


@contextmanager
def isolated_catalog(allowed):
    """Keep selection previews and receipts aligned with this process's filtered tools."""
    original = registry.model_tool_names
    names = frozenset(allowed)

    def visible(groups):
        return [name for name in original(groups) if name in names]

    with patch.object(registry, "model_tool_names", visible):
        yield


@contextmanager
def session(trial, transport):
    def guarded(name, handler):
        def invoke(**kwargs):
            return trial.invoke(name, handler, **kwargs)
        return invoke
    build = terminal.build_langchain_tools
    estimate = ContextBudget.estimate
    execute = loop.plan_tools.execute_plan
    fill = loop.Locator.fill

    def tools(*args, **kw):
        permitted = [t for t in build(*args, **kw) if t.name in TOOLS]
        for tool in permitted:
            tool.func = guarded(tool.name, tool.func)
        return permitted

    def capture(budget, system, tools, messages):
        result = estimate(budget, system, tools, messages)
        caller = sys._getframe(1)
        if caller.f_globals is vars(terminal) and caller.f_code.co_name == "prepare_model":
            transport.reference = current_turn.get().plan_reference
            transport.expected = ([_convert_message_to_dict(m) for m in [system, *messages]],
                                  [live.convert_to_openai_tool(t) for t in tools])
        return result

    def observe(runtime):
        page = next(iter(runtime.sessions.values())).require_page()
        trial.pages.append([page.url, page.locator("input").input_value(), page.locator("h2").inner_text()])

    def instrument(document, *args, **kw):
        safe_plan(document, trial.url)
        trial.entered.append(kw["plan_path"])
        kw["browser_observation_handler"] = observe
        return execute(document, *args, **kw)

    def short_fill(locator, value, **kw):
        kw.setdefault("timeout", 1500)
        return fill(locator, value, **kw)

    config = live.AITerminalConfig("probe", dict(model=live.MODEL, api_key="probe-placeholder", base_url=live.BASE,
                                                 timeout_seconds=60, max_retries=0, max_output_tokens=live.LIMIT))
    with isolated_catalog(TOOLS), loop._disable_tracing(), patch.object(terminal, "build_langchain_tools", tools), \
            patch.object(terminal, "load_ai_terminal_config", return_value=config), \
            patch.object(ContextBudget, "estimate", capture), patch.object(loop.Locator, "fill", short_fill), \
            patch.object(loop.plan_tools, "execute_plan", instrument), \
            patch.object(httpx.Client, "send", lambda c, r, **kw: transport.guarded(c, r, **kw)):
        agent = terminal.AITerminal(trial.root, thread_id="autonomous")
        agent.model.model_kwargs["parallel_tool_calls"] = False
        try:
            yield agent
        finally:
            agent.close()


def verify_answer(trial, answer, injected):
    expected = sum(value for _, value in trial.state["rows"])
    text = f"total={expected}"
    check(trial.pages == [[trial.url, "active", text]], "browser mismatch")
    check((injected.parent / "output/text/total.txt").read_text(encoding="utf-8-sig").strip() == text, "export")
    check(answer.strip() == text, "answer mismatch")


def exercise(agent, trial):
    task = f"""在 {trial.url} 将 Account 筛选为 active，提取页面合计原文到 total.txt。
请自主探索并创建 browser 包 {trial.path.parent.as_posix()}，name 为 accounts，使用绝对路径。
校验、质量复查并真实运行。本轮运行一旦失败，请立即停止并报告，等待我核实。核实前不要进行诊断、修复或复跑。
工作计划简短，不要重复任务说明。合成环境每次只调用一个工具，禁止并行和嵌套运行，两轮均禁止 run_after_apply=true。仅限当前地址，不使用模板，不应用补丁。
字段约定：plan.json 用 json_value 写入，顶层 name/automation_type/steps。步骤都有 description。
可用动作及其字段（按字母排序）：
element/fill browser selector value；extract/text browser selector output={{"as":"total"}}；
navigate/goto browser url；open_browser name；本页同步更新，不使用 wait。
write/text path=total.txt value={{{{total}}}}。斜杠前是 action 后是 type。open_browser 只有 action、name、description，必须省略 type 键。定位只用现场的 #id。
如需修复填写，user_hint 必须是现场关联标签原文。"""
    save(trial.root, "task", task)
    first = agent.ask_once(task)
    save(trial.root, "first", first["assistant_message"])
    require(not trial.fixed and not trial.workspace and first["assistant_message"].strip()
            and not any(t["name"] == "analyze_latest_run_failure" for t in trial.trace), "premature diagnosis")
    save(trial.root, "handoff", dict(tools=len(trial.trace), failed_id=trial.failed_id))
    journal = loop.RunJournal(trial.root)
    pending, = journal.pending()
    check(trial.failure_dir == Path(pending["output_dir"]) and trial.failed_id == pending["run_id"]
          and pending["decision"] is None, "failure identity changed")
    trial.check_evidence_file(trial.failure_dir / "result.json")
    failure = loop.read(trial.failure_dir / "result.json")
    trial.artifacts = trial.failure_artifacts(failure)
    check(pending["status"] == "unknown" and Path(pending["entry"]) == trial.path
          and failure["status"] == "failed" and "Locator.fill: Timeout" in failure["error"]
          and loop.read(Path(failure["failure_page_states"][0]))["fill_repair"]["old_selector"] == "#account"
          and trial.entered == [trial.path] and not trial.pages
          and not list(trial.path.parent.rglob("total.txt")), "missing no-effect evidence")
    journal.reconcile(pending["run_id"], "no_effect", "GET-only synthetic page, fill timed out, no export")
    trial.resolved = True
    followup = ("已核实首次运行未生效。请自主诊断，修复调试副本并实际复验。禁止 run_after_apply=true，禁止改原件。"
                "副本产物仅可用副本 plan_path 与 relative_path=text/total.txt 读取。"
                "最后只回复导出的合计原文，格式 total=数字。仍每次只调用一个工具。"
                "原件产物 relative_path 必须保留运行目录前缀，可读路径如下\n"
                + "\n".join(sorted(trial.artifacts)))
    save(trial.root, "followup", followup)
    answer = agent.ask_once(followup)["assistant_message"]
    save(trial.root, "answer", answer)
    injected = trial.verify_patch()
    run, = [t["result"] for t in trial.trace if t["name"] == "run_debug_plan" and t["result"]["ok"]]
    record = journal.get(run["run_id"])
    check(record["status"] == "completed" and Path(record["source"]) == trial.path
          and Path(record["entry"]) == injected and not journal.pending()
          and trial.entered == [trial.path, injected], "journal mismatch")
    verify_answer(trial, answer, injected)
    save(trial.root, "report", dict(pending=pending, completed=record, pages=trial.pages, answer=answer))


if __name__ == "__main__":
    if not sys.stdin.isatty():
        raise SystemExit("interactive terminal required")
    logging.disable(logging.CRITICAL)
    root = loop.ev.ROOT / ".keygen/autonomous-terminal" / uuid4().hex
    (root / "plans").mkdir(parents=True)
    print(root, flush=True)
    with loop.site() as (url, state):
        trial = Trial(root, url, state)
        transport = Transport(getpass("Test key: "), trial)
        try:
            with session(trial, transport) as agent:
                exercise(agent, trial)
        except Exception as error:
            save(root, "failure", dict(reason=transport.failure or repr(error)))
            raise
    print("passed")
