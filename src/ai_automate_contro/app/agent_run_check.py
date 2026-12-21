from __future__ import annotations

import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch


def check_agent_run() -> dict[str, Any]:
    from ai_automate_contro.app.cli import run_cplan_cli

    failures = {}
    with TemporaryDirectory(prefix="cplan-agent-") as temp:
        root = Path(temp).resolve()
        package = root / "plans" / "demo"
        children = package / "sub-plans"
        children.mkdir(parents=True)
        entry = package / "plan.json"
        output = package / "output"
        sentinel = output / "json" / "sentinel.json"
        write = {"action": "write", "type": "json", "path": "sentinel.json", "value": "{{label}}"}
        variables = {"label": "initial", "count": 1, "flag": True}

        def plan(*steps):
            data = dict(name="demo", automation_type="browser", variables=variables, steps=steps)
            entry.write_text(json.dumps(data), encoding="utf-8")

        def invoke(name, status="rejected", *, raw=None, args=None, reason=None, **changes):
            request = {"version": 1, "request_id": name, "variables": {}, **changes}
            stdin = StringIO(json.dumps(request) if raw is None else raw)
            stdout, stderr = StringIO(), StringIO()
            argv = ["--file", str(entry)] if args is None else args
            original = entry.read_bytes()
            with patch("sys.stdin", stdin), redirect_stdout(stdout), redirect_stderr(stderr):
                code = run_cplan_cli(root, ["agent-run", *argv])
            text = stdout.getvalue()
            receipt = json.loads(text)
            directory = output / f"agent-{name}"
            rejected = status == "rejected"
            if not (
                code == {"passed": 0, "failed": 1, "rejected": 2, "stopped": 3, "unknown": 4}[status]
                and len(text.splitlines()) == 1
                and set(receipt) == {"version", "request_id", "status", "output_dir", "error"}
                and receipt["version"] == 1 and receipt["status"] == status
                and (reason is None or reason in receipt["error"])
                and receipt["request_id"] == (None if raw is not None or args is not None or "request_id" in changes else name)
                and (receipt["error"] is None if status == "passed" else bool(receipt["error"]))
                and entry.read_bytes() == original
                and (receipt["output_dir"] is None and not sentinel.exists() if rejected else
                     Path(receipt["output_dir"]) == directory and (
                         not (directory / "result.json").exists() if status == "unknown"
                         else _read(directory / "result.json")["status"] == status
                     ))
            ):
                failures[name] = dict(code=code, stdout=text, stderr=stderr.getvalue(), sentinel=sentinel.exists())
            return directory

        plan(write)
        invoke("arguments", args=[])
        invoke("syntax", raw="{")
        invoke("duplicate", raw='{"version":1,"request_id":"duplicate","variables":{"count":1,"count":2}}')
        invoke("invalid-id", request_id="../outside")
        invoke("version", version=True)
        invoke("field", extra=True)
        invoke("unknown", variables={"missing": 1})
        invoke("boolean", variables={"count": True})
        invoke("number", variables={"flag": 1})
        invoke("template", variables={"label": "prefix {{plan_dir}}"}, reason="模板")
        invoke("infinite", raw='{"version":1,"request_id":"infinite","variables":{"count":Infinity}}')
        variables["plan_dir"] = "reserved"
        plan(write)
        invoke("builtin", variables={"plan_dir": "changed"}, reason="内置变量")
        del variables["plan_dir"]

        confirm = {"action": "manual_confirm", "prompt": "stop"}
        loop = {"action": "foreach", "items": [1], "steps": [confirm]}
        child = {"action": "run_sub_plan", "path": "sub-plans/blocked-plan.json"}
        (children / "blocked-plan.json").write_text(json.dumps({"steps": [loop]}), encoding="utf-8")
        (children / "safe-plan.json").write_text(json.dumps({"steps": [write]}), encoding="utf-8")
        trigger = dict(child, path="sub-plans/safe-plan.json")
        event = {"action": "event", "type": "response", "browser": "demo", "url": "about:blank", "trigger": trigger}
        for name, step in {
            "nested": child,
            "platform": dict(event, platform_overrides={"default": {"trigger": {"path": child["path"]}}}),
            "unresolved": dict(child, path="sub-plans/{{missing}}-plan.json"),
            "command": {"action": "command", "type": "run", "command": "unused"},
            "ai": {"action": "ai", "type": "connectivity", "service": "default", "input": "unused",
                   "output": {"as": "unused"}, "path": "unused.json"},
            "mixed": {"action": "open_desktop", "name": "desktop", "backend": "auto"},
        }.items():
            plan(write, {"action": "if", "condition": {"type": "equals", "left": 0, "right": 1}, "then": [step]})
            invoke(name, reason="manual_confirm" if name in {"nested", "platform"} else None)

        plan(write)
        config = package / "config.json"
        config.write_text('{"post_run_inspection":{"enabled":true}}', encoding="utf-8")
        invoke("inspection")
        config.write_text("{}", encoding="utf-8")
        plan({"action": "print", "message": "no writes"})
        with patch("ai_automate_contro.engine.executor.ActionExecutor.run", side_effect=KeyboardInterrupt):
            invoke("interrupted", "stopped")
        with patch("ai_automate_contro.engine.executor.execute_plan", side_effect=RuntimeError("lost result")) as run:
            invoke("lost", "unknown", reason="lost result")
            invoke("lost", "rejected")
            if run.call_count != 1:
                failures["lost"] = "状态未知时重复启动"

        directory = invoke("reserved", "passed")
        result = (directory / "result.json").read_bytes()
        plan(write)
        invoke("reserved")
        if (directory / "result.json").read_bytes() != result:
            failures["reserved"] = "重复 ID 覆盖了原报告"

        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text('"旧值"', encoding="utf-8")
        plan({"action": "variable", "type": "copy", "source": "missing", "target": "value"})
        failed = invoke("failure", "failed")
        if _read(failed / "write_receipts.json") != {"items": [], "truncated": False} or _read(sentinel) != "旧值":
            failures["failure"] = "旧文件归属错误"

        plan({"action": "foreach", "items": list(range(21)), "steps": [write]})
        passed = invoke("overwrite", "passed", variables={"label": "新值", "flag": False, "count": 2.5})
        receipts = _read(passed / "write_receipts.json")
        expected = {"type": "json", "relative_path": "json/sentinel.json", "append": False}
        if _read(sentinel) != "新值" or receipts != {"items": [expected] * 20, "truncated": True}:
            failures["overwrite"] = receipts
    return {"name": "agent_run_v1", "passed": not failures, "detail": failures}


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
