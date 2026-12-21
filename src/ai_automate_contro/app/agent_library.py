"""Search a host-selected set of trusted plans and run one by session ID."""

from __future__ import annotations

from pathlib import Path

from ai_automate_contro.app.agent_match import match_plans
from ai_automate_contro.app.agent_repair import inspect_failure, run_and_bind
from ai_automate_contro.app.agent_run import REQUEST_ID_PATTERN
from ai_automate_contro.app.agent_stdio import schema, serve_tools
from ai_automate_contro.plans.packages import summarize_plan


def serve(root: Path, entries: list[Path]) -> int:
    paths = {}
    plans = []
    for index, entry in enumerate(dict.fromkeys(path.resolve() for path in entries), 1):
        if entry.name != "plan.json" or not entry.is_file():
            raise ValueError(f"请指定可信包的 plan.json：{entry}")
        plan_id = f"p{index}"
        paths[plan_id] = entry
        summary = summarize_plan(entry, root)
        fields = ("name", "tags", "automation_type", "variables")
        plans.append({"plan_id": plan_id, **{key: summary[key] for key in fields}})

    failures = {}
    reference = {
        "plan_id": {"type": "string"},
        "run_request_id": {"type": "string", "pattern": f"^{REQUEST_ID_PATTERN}$"},
    }
    run_schema = schema({
        "plan_id": {"type": "string"},
        "variables": {"type": "object", "additionalProperties": {"type": ["string", "number", "boolean"]}},
    })
    identifier = {"type": "string", "pattern": f"^{REQUEST_ID_PATTERN}$"}
    batch = {"plan_id": {"type": "string"}, "batch_id": identifier}
    tools = {
        "plan_batch_status": (
            "只读核实批次已完成项数与下一索引。未知或失败时核实现场，禁止自动重试。",
            schema(batch),
        ),
        "plan_batch_next": (
            "按明确授权只执行 index 指向的一项。每次传入相同有序清单，item_id 在包内跨批次防重。",
            schema({**batch, "index": {"type": "integer", "minimum": 0}, "items": {
                "type": "array", "minItems": 1, "maxItems": 100, "items": {
                    "type": "object", "additionalProperties": False, "required": ["item_id", "variables"],
                    "properties": {"item_id": identifier, "variables": run_schema["properties"]["variables"]},
                },
            }}),
        ),
        "plan_match": (
            "按任务描述匹配计划并提取显式参数。仅建议，核对意图和副作用后再选择执行。",
            schema({"query": {"type": "string"}}),
        ),
        "plan_diagnose": (
            "诊断本服务指定计划的失败运行。passed 表示诊断完成。",
            schema(reference),
        ),
        "plan_repair": (
            "按原目标提示生成定位修复候选。只校验副本，不重跑、不改原件。",
            schema({**reference, "user_hint": {"type": "string"}}),
        ),
        "plan_search": (
            "按名称或标签检索宿主绑定的计划。空字符串列出全部，结果中的 ID 仅本次服务有效。",
            schema({"query": {"type": "string"}}),
        ),
        "plan_preflight": (
            "静态检查可信计划和外部变量，返回可覆盖的变量类型。不会执行动作或预留运行编号。",
            run_schema,
        ),
        "plan_run": (
            "按明确选择的 ID 运行可信计划，可能有外部副作用。状态未知时先核查，禁止自动重试。",
            run_schema,
        ),
    }

    async def call(name: str, arguments: dict) -> dict:
        import anyio

        request_id = arguments["request_id"]
        if name == "plan_search":
            query = arguments["query"].strip().casefold()
            matches = [
                plan for plan in plans
                if any(query in text.casefold() for text in (plan["name"], *plan["tags"]))
            ]
            return dict(request_id=request_id, status="passed", plans=matches)
        if name == "plan_match":
            suggestions = await anyio.to_thread.run_sync(match_plans, plans, paths, arguments["query"])
            return dict(request_id=request_id, status="passed", **suggestions)
        if name in ("plan_diagnose", "plan_repair"):
            return await anyio.to_thread.run_sync(inspect_failure, failures, root, arguments)
        entry = paths.get(arguments["plan_id"])
        if entry is None:
            return dict(version=1, request_id=request_id, status="rejected", output_dir=None, error="未知 plan_id")
        if name in ("plan_batch_next", "plan_batch_status"):
            from ai_automate_contro.app.agent_batch import batch_call

            return await anyio.to_thread.run_sync(batch_call, root, entry, arguments)
        if name == "plan_preflight":
            from ai_automate_contro.app.agent_preflight import preflight_with_types

            try:
                _, variable_types = await anyio.to_thread.run_sync(
                    preflight_with_types, entry, root, arguments["variables"],
                )
            except Exception as exc:
                return dict(request_id=request_id, status="rejected", error=str(exc))
            return dict(request_id=request_id, status="passed", variable_types=variable_types)
        return await anyio.to_thread.run_sync(
            run_and_bind, failures, root, entry, arguments, abandon_on_cancel=False,
        )

    return serve_tools("cplan-library", tools, call)
