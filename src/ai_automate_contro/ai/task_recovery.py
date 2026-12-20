"""Selective task handoff and read-only hints from verified historical runs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from ai_automate_contro.ai.plan_quality import compute_plan_signature
from ai_automate_contro.ai.run_turn import unique_fields
from ai_automate_contro.ai.session_store import current_ai_terminal_session
from ai_automate_contro.ai.terminal_context import merge_terminal_context


def create_task_thread(terminal, source_id: str) -> str:
    if terminal._pending_attachments:
        raise ValueError("当前有待发附件，请先处理附件再恢复任务。")
    source = terminal.graph.get_state({"configurable": {"thread_id": source_id}})
    if source.interrupts or terminal._current_interrupts():
        raise ValueError("当前或源线程有待审批操作，请在对应线程处理后再恢复任务。")
    values = source.values
    goal = values.get("work_plan_goal")
    if not goal or goal["status"] not in ("active", "blocked") or not values.get("work_plan_items"):
        raise ValueError("源线程没有进行中或已阻塞的工作目标和步骤。")
    update = {key: values[key] for key in ("work_plan_goal", "work_plan_items", "work_plan_summary")
              if key in values}
    # Tool callbacks can update the session index while a graph turn is still running.
    session = current_ai_terminal_session(terminal.checkpointer, source_id, project_root=terminal.project_root)
    merged = merge_terminal_context(values, session.context_state if session else {})
    if entry := merged.get("current_plan_path"):
        update["current_plan_path"] = entry
    thread_id = f"task-{uuid4().hex}"
    terminal.graph.update_state({"configurable": {"thread_id": thread_id}}, update)
    return thread_id


def execution_hint(entry: Path, record: sqlite3.Row) -> str:
    if (record["status"] != "completed" or record["decision"] is not None
            or entry.name != "plan.json" or Path(record["source"]) != entry or Path(record["entry"]) != entry):
        return ""
    age = datetime.now(timezone.utc) - datetime.fromisoformat(record["finished_at"])
    if not timedelta() <= age <= timedelta(days=7) or compute_plan_signature(entry) != record["signature"]:
        return ""
    directory = Path(record["output_dir"])
    if (directory.parent != entry.parent / "output" or not directory.name.endswith("-" + record["run_id"])
            or directory.resolve(strict=True) != directory):
        raise ValueError("历史运行目录与原件或运行编号不符")
    reports = []
    for filename in ("state.json", "result.json"):
        path = directory / filename
        if path.resolve(strict=True) != path:
            raise ValueError(f"历史运行证据位置不符 {path}")
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        if (not isinstance(data, dict) or data.get("status") != "passed"
                or data.get("plan_path") != str(entry) or data.get("output_dir") != str(directory)
                or not isinstance(data.get("run_name"), str) or not data["run_name"].strip()):
            raise ValueError(f"历史运行身份或状态不符 {path}")
        reports.append(data)
    state, result = reports
    if state["run_name"] != result["run_name"]:
        raise ValueError("历史运行证据的运行名不一致")
    step = state.get("current_step")
    location = ""
    if isinstance(step, dict) and step.get("status") == "finished" and type(step.get("step")) is int:
        location = f"可从当时结束的第 {step['step']} 个执行步骤核对现场。"
    return (
        f"历史执行线索 run_id={record['run_id']}。同版原件当次执行成功，"
        f"可查 {directory} 下的 state.json 和 result.json。{location}"
        "须重新核对现场与业务结果，不能据此授权、重放或宣告验收通过。"
    )
