"""Explicit, isolated real-model experiment. Run in a dedicated process."""
from collections import defaultdict
from contextlib import closing
from getpass import getpass
import json
import logging
import os
import re
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.utils.function_calling import convert_to_openai_tool
from openai._streaming import SSEDecoder
from playwright.sync_api import sync_playwright

import account_agent_eval as ae
from probe_tool_selection import AITerminalConfig, BASE, MODEL


CASES = ("baseline", "defect", "seed", "locators")
LIMIT = 4096
TRACING = ("LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING", "LANGSMITH_TRACING_V2")


class ProbeError(ValueError):
    """Only local diagnostics may be propagated to the scorer."""


def check_stream(data, key):
    # Buffer before opening the SDK iterator. An error event may follow valid text.
    parts = defaultdict(list)
    call_ids = {}
    indexes = set()
    for event in SSEDecoder().iter_bytes(iter([data])):
        if event.event or not event.data:
            raise ProbeError("unexpected SSE event")
        if event.data == "[DONE]":
            break
        frame = json.loads(event.data, object_pairs_hook=ae._unique)
        if "error" in frame or key in json.dumps(frame, ensure_ascii=False):
            raise ProbeError("unsafe response")
        # LangChain skips content.delta, falls back to chunk.choices, and reads
        # only the first choice. Reject alternate shapes before either parser.
        choices = frame["choices"]
        if "chunk" in frame or "type" in frame:
            raise ProbeError("unexpected stream envelope")
        if choices == [] and frame.get("usage") is not None:
            continue
        if len(choices) != 1 or choices[0]["index"] != 0:
            raise ProbeError("expected one choice")
        delta = choices[0]["delta"]
        if (delta.get("role") not in (None, "assistant")
                or set(delta) - {"role", "content", "reasoning_content", "refusal", "tool_calls"}):
            raise ProbeError("unexpected delta")
        for field in ("content", "reasoning_content", "refusal"):
            parts[field].append(delta.get(field) or "")
        seen = set()
        for call in delta.get("tool_calls") or []:
            index = call["index"]
            if type(index) is not int or index < 0:
                raise ProbeError("unexpected tool index")
            # merge_lists retains distinct calls for conflicting IDs and
            # duplicate first-frame indices. Never combine those arguments.
            identifier = call.get("id")
            if index in seen or (identifier and call_ids.setdefault(index, identifier) != identifier):
                raise ProbeError("ambiguous tool call")
            seen.add(index)
            indexes.add(index)
            parts[index, "id"].append(identifier or "")
            for field in ("name", "arguments"):
                parts[index, field].append(call["function"].get(field) or "")
    if key.encode() in data:
        raise ProbeError("unsafe response")
    for values in parts.values():
        text = "".join(values)
        # Both answer and arguments are inner JSON. Decode Unicode escapes even
        # in incomplete JSON, before LangChain can parse any partial arguments.
        decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), text)
        if key in text or key in decoded:
            raise ProbeError("unsafe response")
    return ["".join(parts[i, "name"]) for i in sorted(indexes)]


class AccountTransport:
    prompt = ae.PROMPT
    page_fields = {"labels", "buttons", "table", "headers", "total_text"}

    def __init__(self, key, task, tools):
        self.key = key
        self.task = json.dumps(task, ensure_ascii=False)
        self.schemas = [convert_to_openai_tool(tool) for tool in tools]
        self.remaining = 6
        self.send = httpx.Client.send
        self.failure = None

    def check(self, request):
        if (request.method != "POST" or str(request.url) != BASE + "/chat/completions"
                or self.remaining <= 0 or self.key.encode() in request.content):
            raise ProbeError("request outside experiment")
        self.check_body(json.loads(request.content, object_pairs_hook=ae._unique))

    def check_body(self, body):
        if (body["model"] != MODEL or body["tools"] != self.schemas or body["stream"] is not True
                or body["max_completion_tokens"] != LIMIT or set(body) - {
                    "model", "tools", "messages", "stream", "max_completion_tokens", "temperature"
                }):
            raise ProbeError("unexpected model parameters")
        messages = body["messages"]
        if messages[:2] != [dict(role="system", content=self.prompt), dict(role="user", content=self.task)]:
            raise ProbeError("unexpected task")
        for message in messages[2:]:
            if message["role"] == "assistant":
                if not message.get("tool_calls"):
                    raise ProbeError("unexpected assistant history")
            elif message["role"] == "tool":
                page = json.loads(message["content"])
                if set(page) != self.page_fields:
                    raise ProbeError("unexpected page result")
            else:
                raise ProbeError("unexpected history")

    def check_reply(self, request, data):
        check_stream(data, self.key)

    def guarded(self, client, request, **kwargs):
        try:
            self.check(request)
            self.remaining -= 1
            original = request.headers["Authorization"]
            request.headers["Authorization"] = "Bearer " + self.key
            try:
                kwargs["follow_redirects"] = False
                with closing(self.send(client, request, **kwargs)) as response:
                    if not response.is_success:
                        raise ProbeError(f"HTTP {response.status_code}")
                    data = response.read()
            finally:
                request.headers["Authorization"] = original
            self.check_reply(request, data)
            return httpx.Response(200, request=request, content=data, headers={"content-type": "text/event-stream"})
        except ProbeError as error:
            self.failure = str(error)
        except Exception as error:
            self.failure = type(error).__name__
        raise ProbeError(self.failure) from None


def invoke(_root, task, queue, key, *, transport=AccountTransport):
    tools = ae._tools(queue)
    guard = transport(key, task, tools)
    config = AITerminalConfig("probe", dict(model=MODEL, api_key="probe-placeholder", base_url=BASE,
                                             timeout_seconds=60, max_retries=0, max_output_tokens=LIMIT,
                                             graph_recursion_limit=24))

    def send(client, request, **kwargs):
        return guard.guarded(client, request, **kwargs)

    try:
        with TemporaryDirectory() as folder, patch.object(httpx.Client, "send", send), \
                patch.object(ae.terminal, "load_ai_terminal_config", return_value=config):
            answer = ae.ask(Path(folder), task, tools, prompt=guard.prompt)
            if key in answer:
                raise ProbeError("unsafe answer")
            return answer
    except Exception as error:
        reason = guard.failure or type(error).__name__
    raise ProbeError(reason) from None


def probe(key, root):
    if not key.strip():
        raise ValueError("缺少模型凭据")
    root.mkdir(parents=True, exist_ok=False)
    groups = {}
    with patch.dict(os.environ, {name: "false" for name in TRACING}), \
            sync_playwright() as playwright, closing(playwright.chromium.launch()) as browser:
        for case in CASES:
            trial = ae.run_trial(browser, case, root / case, key, invoke=invoke)
            groups[case] = [trial]
            if not trial["ok"]:
                break
    skipped = [case for case in CASES if case not in groups]
    summary = ae.summarize(groups)
    summary.pop("consecutive_pass_rate")
    summary.pop("first_pass_rate")
    report = dict(summary, ok=not skipped and summary["ok"], model=MODEL, groups=groups, skipped=skipped)
    ae.ev._save(root, "report", report)
    return report


def main():
    if not sys.stdin.isatty():
        raise SystemExit("仅支持交互终端。")
    logging.disable(logging.CRITICAL)
    root = ae.ev.ROOT / ".keygen/account-real" / uuid4().hex
    key = getpass("Test key: ")
    print(root, flush=True)
    report = probe(key, root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
