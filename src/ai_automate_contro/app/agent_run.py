"""One synchronous, non-interactive cplan invocation per process."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any

from ai_automate_contro.app.errors import UserFacingError
from ai_automate_contro.support.paths import path_from_text


REQUEST_ID_PATTERN = r"[a-zA-Z0-9_-]{1,64}"
EXIT_CODES = {"passed": 0, "failed": 1, "rejected": 2, "stopped": 3, "unknown": 4}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 字段重复：{key}")
        result[key] = value
    return result


def _invalid_number(value: str) -> None:
    raise ValueError(f"非法 JSON 数值：{value}")


def _read_request() -> dict[str, Any]:
    data = getattr(sys.stdin, "buffer", sys.stdin).read()
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    request = json.loads(data, object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    if not isinstance(request, dict):
        raise ValueError("请求必须为 JSON 对象。")
    key = request.get("request_id")
    if not isinstance(key, str) or not re.fullmatch(REQUEST_ID_PATTERN, key):
        raise ValueError("request_id 必须是 1 至 64 个 ASCII 字母、数字、下划线或连字符。")
    return request


@contextmanager
def _diagnostics_only():
    # Redirect inherited stdout too, including writes that bypass Python print().
    with redirect_stdout(sys.stderr):
        sys.stderr.flush()
        saved = os.dup(1)
        try:
            os.dup2(2, 1)
            yield
        finally:
            try:
                os.dup2(saved, 1)
            finally:
                os.close(saved)


def _execute(entry: Path, root: Path, plan: dict, variables: dict, directory: Path) -> tuple[str, str | None]:
    from ai_automate_contro.engine.actions.files import observe_writes, record_write_receipt
    from ai_automate_contro.engine.executor import execute_plan

    receipts = {"items": [], "truncated": False}

    def record(run_dir: Path, path: Path, category: str, append: bool, match: bool | None) -> None:
        if run_dir == directory:
            record_write_receipt(receipts, directory.parent, path, category, append, match)

    def deny(_prompt: str) -> bool:
        return False

    try:
        with observe_writes(record):
            result = execute_plan(
                plan, root, plan_path=entry, output_dir=directory, variable_overrides=variables,
                manual_confirmation_handler=deny, inspection_confirmation_handler=deny, log_echo=False,
            )
        return result.status, result.error
    except Exception as exc:
        # execute_plan re-raises action errors after persisting the terminal result.
        try:
            report = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise exc
        if (isinstance(report, dict) and report.get("status") == "failed"
                and report.get("output_dir") == str(directory) and report.get("plan_path") == str(entry)
                and report.get("error") == str(exc)):
            return "failed", str(exc)
        raise
    finally:
        with (directory / "write_receipts.json").open("x", encoding="utf-8") as stream:
            json.dump(receipts, stream, ensure_ascii=False, indent=2)


def run_agent_cli(root: Path, parser: argparse.ArgumentParser, argv: list[str]) -> int:
    request_id = directory = error = None
    status = "rejected"
    try:
        args = parser.parse_args(argv)
        request = _read_request()
        request_id = request["request_id"]
        if set(request) != {"version", "request_id", "variables"}:
            raise ValueError("请求字段必须为 version、request_id、variables。")
        if type(request["version"]) is not int or request["version"] != 1:
            raise ValueError("version 必须是整数 1。")
        variables = request["variables"]
        if not isinstance(variables, dict):
            raise ValueError("variables 必须是 JSON 对象。")
        with _diagnostics_only():
            from ai_automate_contro.app.agent_preflight import preflight

            entry = path_from_text(args.file).resolve()
            plan = preflight(entry, root, variables)
            output = (entry.parent / "output").resolve() / f"agent-{request_id}"
            output.mkdir(parents=True, exist_ok=False)
            directory = output
            status = "unknown"
            status, error = _execute(entry, root, plan, variables, directory)
    except (Exception, KeyboardInterrupt) as exc:
        error = str(exc) or type(exc).__name__
        if isinstance(exc, UserFacingError):
            error = " ".join([error, *exc.details])
    receipt = dict(version=1, request_id=request_id, status=status,
                   output_dir=str(directory) if directory else None, error=error)
    print(json.dumps(receipt, separators=(",", ":")), flush=True)
    return EXIT_CODES[status]
