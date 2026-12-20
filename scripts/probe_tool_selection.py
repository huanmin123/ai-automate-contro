"""Single-request terminal selection probe. Run as a separate process."""
from contextlib import closing
from getpass import getpass
import json
import logging
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ai_automate_contro.ai import terminal
from ai_automate_contro.ai.terminal_config import AITerminalConfig
from ai_automate_contro.ai.terminal_tool_registry import DEFAULT_TOOL_GROUPS, model_tool_names
from ai_automate_contro.ai.tool_schemas import SelectToolGroupsArgs
from langchain_core.messages import AIMessage, HumanMessage


BASE = "https://aijh.huanmin.top/v1"
MODEL = "deepseek-v4.1-flash"
TASK = "请列出当前已有的定时计划。只查询，不要创建、修改或运行任何计划。"
THREAD = "selection-probe"
LIMIT = 512


def guarded_send(send, report):
    def guarded(client, request, **kwargs):
        if report["requests"] or request.method != "POST" or str(request.url) != BASE + "/chat/completions":
            raise ValueError("unexpected request")
        body = json.loads(request.content)
        messages = [
            {"role": "system", "content": terminal.build_system_prompt()},
            {"role": "user", "content": TASK},
        ]
        if (body.get("model") != MODEL or body.get("messages") != messages
                or body.get("max_completion_tokens") != LIMIT or "max_tokens" in body
                or [tool["function"]["name"] for tool in body["tools"]] != model_tool_names(DEFAULT_TOOL_GROUPS)):
            raise ValueError("unexpected terminal payload")
        report["requests"] = 1
        kwargs["follow_redirects"] = False
        response = send(client, request, **kwargs)
        report["http_status"] = response.status_code
        return response

    return guarded


def deny_graph_tools(*args, **kwargs):
    raise RuntimeError("probe stopped before tool dispatch")


def preview(agent, message):
    if not isinstance(message, AIMessage) or message.invalid_tool_calls or len(message.tool_calls) != 1:
        return None
    call, = message.tool_calls
    if call["name"] != "select_tool_groups" or not call["id"]:
        return None
    groups = SelectToolGroupsArgs.model_validate(call["args"]).groups
    if "schedule" not in groups or len(set(groups)) != len(groups) or {"browser", "desktop"} <= set(groups):
        return None
    selector = next(t for t in agent.tools if t.name == "select_tool_groups")
    result = json.loads(selector.invoke(call["args"]))
    if result.get("ok") and "list_schedules" in result["tools"] and "run_schedule_now" not in result["tools"]:
        return result["groups"]
    return None


def probe(key: str) -> dict:
    report = dict(ok=False, model=MODEL, requests=0, output_limit=LIMIT, http_status=None)
    config = AITerminalConfig("probe", dict(model=MODEL, api_key=key, base_url=BASE,
                                              max_retries=0, max_output_tokens=LIMIT, timeout_seconds=60, temperature=0))
    start = perf_counter()
    with TemporaryDirectory() as folder:
        root = Path(folder)
        try:
            with patch.object(terminal, "load_ai_terminal_config", return_value=config), \
                    patch.object(terminal, "handle_group_call", deny_graph_tools), \
                    patch.object(httpx.Client, "send", guarded_send(httpx.Client.send, report)), \
                    closing(terminal.AITerminal(root, thread_id=THREAD)) as agent:
                state = agent.graph.invoke({"messages": [HumanMessage(content=TASK)]},
                                           agent._graph_config(), interrupt_after=["model"])
                report["groups"] = preview(agent, state["messages"][-1])
                report["ok"] = bool(report["groups"]) and report["requests"] == 1
        except Exception as error:
            report["error_type"] = type(error).__name__
            if error.__cause__:
                report["cause_type"] = type(error.__cause__).__name__
        report["seconds"] = perf_counter() - start
    return report


def main():
    if not sys.stdin.isatty():
        raise SystemExit("请在交互终端输入测试凭据。")
    key = getpass("Test key: ")
    if not key:
        raise SystemExit("未输入凭据。")
    logging.disable(logging.CRITICAL)
    for name in ("LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING", "LANGSMITH_TRACING_V2"):
        os.environ[name] = "false"
    parent = ROOT / ".keygen"
    parent.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix="selection-", dir=parent)) / "report.json"
    report = probe(key)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(target)
    print(json.dumps(report, ensure_ascii=False))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
