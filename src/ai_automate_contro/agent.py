"""Synchronous SDK for a trusted local plan. Never retry an uncertain run."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from ai_automate_contro.app.agent_run import EXIT_CODES, REQUEST_ID_PATTERN, _unique_object
from ai_automate_contro.support.paths import path_from_text


def run_plan(file: str | Path, *, request_id: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Run one plan under the installed cplan project-root rules and return its v1 receipt."""
    from ai_automate_contro.app.entrypoints import _resolve_project_root

    return _run_plan(path_from_text(file).resolve(), _resolve_project_root(), request_id, variables)


def _run_plan(entry: Path, root: Path, request_id: str, variables: dict[str, Any]) -> dict[str, Any]:
    valid_id = isinstance(request_id, str) and re.fullmatch(REQUEST_ID_PATTERN, request_id)
    key = request_id if valid_id else None
    request = dict(version=1, request_id=request_id, variables=variables)
    try:
        if not isinstance(variables, dict) or not all(isinstance(k, str) for k in variables):
            raise ValueError("variables 必须是字符串键的 JSON 对象。")
        payload = json.dumps(request, allow_nan=False).encode("utf-8")
        env = os.environ.copy()
        env["AI_AUTOMATE_PROJECT_ROOT"] = str(root)
        # Source-tree cplan.py adds src to sys.path only in the parent.
        paths = [str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH")]
        env["PYTHONPATH"] = os.pathsep.join(filter(None, paths))
        process = subprocess.Popen(
            [sys.executable, "-P", "-m", "ai_automate_contro.app.entrypoints",
             "agent-run", "--file", str(entry)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
        )
    except (ValueError, TypeError, OSError) as exc:
        return dict(version=1, request_id=key, status="rejected", output_dir=None, error=str(exc))
    try:
        with process:
            stdout, _ = process.communicate(payload)
        return _read_receipt(stdout, process.returncode, entry, key)
    except (ValueError, TypeError, OSError) as exc:
        return dict(version=1, request_id=key, status="unknown", output_dir=None, error=str(exc))


def _read_receipt(stdout: bytes, returncode: int, entry: Path, key: str | None) -> dict[str, Any]:
    lines = stdout.decode("utf-8").splitlines()
    if len(lines) != 1:
        raise ValueError(f"agent-run 回执行数异常：{len(lines)}，退出码 {returncode}")
    receipt = json.loads(lines[0], object_pairs_hook=_unique_object)
    if not isinstance(receipt, dict) or set(receipt) != {"version", "request_id", "status", "output_dir", "error"}:
        raise ValueError("agent-run 回执字段不完整或未知")
    status = receipt["status"]
    output = receipt["output_dir"]
    error = receipt["error"]
    expected = (entry.parent / "output").resolve() / f"agent-{key}"
    if (
        type(receipt["version"]) is not int or receipt["version"] != 1
        or receipt["request_id"] != key or EXIT_CODES.get(status) != returncode
        or (status == "rejected" and output is not None)
        or (status != "rejected" and (key is None or output != str(expected)))
        or (error is not None if status == "passed" else not isinstance(error, str))
    ):
        raise ValueError(f"agent-run 回执与请求或退出码 {returncode} 不一致")
    return receipt
