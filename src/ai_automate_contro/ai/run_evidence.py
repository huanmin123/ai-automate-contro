"""Inspect local executor records without settling or retrying the journal entry."""
from __future__ import annotations

import json
from pathlib import Path
import stat

from ai_automate_contro.ai.run_turn import unique_fields


_FINAL = {"passed", "failed", "stopped"}
_STATES = _FINAL | {"created", "running", "waiting"}


def _invalid_number(value: str):
    raise ValueError(f"无效 JSON 数值 {value}")


def read_evidence_json(path: Path) -> object:
    data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields, parse_constant=_invalid_number)
    # Reject exponent overflow and lone surrogates before using either report.
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return data


def _read(record: dict, filename: str, statuses: set[str]) -> dict:
    entry = Path(record["entry"])
    directory = Path(record["output_dir"])
    path = directory / filename
    try:
        if (not entry.is_absolute() or entry.name != "plan.json"
                or directory.parent != entry.parent / "output"
                or not directory.name.endswith("-" + record["run_id"])
                or directory.resolve(strict=True) != directory):
            raise ValueError("运行目录与实际入口或运行编号不符")
        if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"运行证据不是原目录中的普通文件 {path}")
        data = read_evidence_json(path)
        if (not isinstance(data, dict) or data.get("plan_path") != record["entry"]
                or data.get("output_dir") != record["output_dir"]
                or not isinstance(data.get("run_name"), str) or not data["run_name"].strip()
                or not isinstance(data.get("status"), str) or data["status"] not in statuses):
            raise ValueError(f"运行证据身份或状态不符 {path}")
    except (OSError, ValueError, RuntimeError) as error:
        return {"path": str(path), "error_type": type(error).__name__, "error": str(error)}
    return {"path": str(path), "data": data}


def local_evidence(record: dict) -> dict:
    state = _read(record, "state.json", _STATES)
    result = _read(record, "result.json", _FINAL)
    differences = []
    if "data" in state and "data" in result:
        differences = [key for key in ("run_name", "status") if state["data"][key] != result["data"][key]]
    return {
        "state": state,
        "result": result,
        "differences": differences,
        "notice": "两份本地记录分别读取，运行中可能变化。请独立核实业务效果，不能据此解除阻断或重放。",
    }
