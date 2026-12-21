from __future__ import annotations

import codecs
import json
from pathlib import Path
from typing import Any

from ai_automate_contro.debug.workspace_io import is_relative_to
from ai_automate_contro.plans.artifacts import list_output_artifacts
from ai_automate_contro.plans.packages import find_latest_run_output
from ai_automate_contro.support.evidence_json import decode_evidence_json
from ai_automate_contro.support.paths import path_from_text


MAX_TEXT_ARTIFACT_BYTES = 64_000
MAX_RUN_LOG_LINES = 200
MAX_RUN_EVENT_LINES = 200
MAX_OUTPUT_ARTIFACTS = 200
TEXT_ARTIFACT_SUFFIXES = {
    ".csv",
    ".html",
    ".json",
    ".jsonl",
    ".log",
    ".md",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
}


def read_run_record_if_exists(path: Path) -> Any | None:
    if not path.exists():
        return None
    return decode_evidence_json(path.read_text(encoding="utf-8"))


def read_latest_run_state_tool(resolve_plan_path: Any, plan_path: str | Path) -> dict[str, Any]:
    resolved_plan_path = resolve_plan_path(plan_path)
    output_dir = find_latest_run_output(resolved_plan_path.parent)
    if output_dir is None:
        return {"ok": True, "output_dir": "", "state": None}
    state_path = output_dir / "state.json"
    state = read_run_record_if_exists(state_path)
    return {
        "ok": True,
        "output_dir": str(output_dir),
        "state": state,
    }


def read_latest_run_report_tool(resolve_plan_path: Any, plan_path: str | Path) -> dict[str, Any]:
    resolved_plan_path = resolve_plan_path(plan_path)
    output_dir = find_latest_run_output(resolved_plan_path.parent)
    if output_dir is None:
        return {"ok": True, "output_dir": "", "path": "", "content": ""}
    report_path = output_dir / "report.md"
    content, truncated = read_text_preview(report_path, max_bytes=MAX_TEXT_ARTIFACT_BYTES)
    return {
        "ok": report_path.exists(),
        "output_dir": str(output_dir),
        "path": str(report_path),
        "content": content,
        "truncated": truncated,
    }


def read_run_log_tool(
    resolve_run_output_dir: Any,
    plan_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    lines: int = 80,
) -> dict[str, Any]:
    run_output_dir = resolve_run_output_dir(plan_path, output_dir)
    log_path = run_output_dir / "run.log"
    resolved_lines = clamp_count(lines, max_count=MAX_RUN_LOG_LINES)
    tail, earlier = _optional_tail(log_path, resolved_lines)
    return {
        "ok": earlier is not None,
        "output_dir": str(run_output_dir),
        "path": str(log_path),
        "lines": tail,
        "has_earlier": earlier,
        "requested_lines": lines,
        "max_lines": MAX_RUN_LOG_LINES,
    }


def _decode_record(line: str) -> Any:
    try:
        return decode_evidence_json(line)
    except (ValueError, RecursionError):
        return {"raw": line}


def read_run_events_tool(
    resolve_run_output_dir: Any,
    plan_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    lines: int = 40,
) -> dict[str, Any]:
    run_output_dir = resolve_run_output_dir(plan_path, output_dir)
    events_path = run_output_dir / "events.jsonl"
    resolved_lines = clamp_count(lines, max_count=MAX_RUN_EVENT_LINES)
    tail, earlier = _optional_tail(events_path, resolved_lines)
    events = [_decode_record(line) for line in tail]
    return {
        "ok": earlier is not None,
        "output_dir": str(run_output_dir),
        "path": str(events_path),
        "events": events,
        "has_earlier": earlier,
        "requested_lines": lines,
        "max_lines": MAX_RUN_EVENT_LINES,
    }


def list_output_artifacts_tool(plan_path: str | Path, *, filter_text: str = "", limit: int = 100) -> dict[str, Any]:
    resolved_limit = clamp_count(limit, max_count=MAX_OUTPUT_ARTIFACTS)
    artifacts = list_output_artifacts(plan_path, filter_text=filter_text, limit=resolved_limit)
    return {
        "ok": True,
        "artifacts": [artifact.to_dict() for artifact in artifacts],
        "requested_limit": limit,
        "max_limit": MAX_OUTPUT_ARTIFACTS,
    }


def read_output_artifact_tool(
    resolve_plan_path: Any,
    plan_path: str | Path,
    relative_path: str | Path,
    *,
    max_bytes: int = MAX_TEXT_ARTIFACT_BYTES,
) -> dict[str, Any]:
    resolved_plan_path = resolve_plan_path(plan_path)
    output_root = (resolved_plan_path.parent / "output").resolve()
    requested_path = path_from_text(relative_path)
    artifact_path, resolution = _resolve_output_artifact_path(
        resolved_plan_path.parent,
        output_root,
        requested_path,
    )
    if not artifact_path.exists() or not artifact_path.is_file():
        raise FileNotFoundError(f"产物不存在：{artifact_path}")
    stat = artifact_path.stat()
    payload: dict[str, Any] = {
        "ok": True,
        "path": str(artifact_path),
        "relative_path": str(artifact_path.relative_to(output_root)),
        "requested_relative_path": str(requested_path),
        "size": stat.st_size,
        "modified_at": stat.st_mtime,
        "content": None,
        "truncated": False,
    }
    if resolution:
        payload["resolved_from_relative_path"] = str(requested_path)
        payload["path_resolution"] = resolution
    if artifact_path.suffix.lower() not in TEXT_ARTIFACT_SUFFIXES:
        return payload
    resolved_max_bytes = max(0, min(int(max_bytes), MAX_TEXT_ARTIFACT_BYTES))
    with artifact_path.open("rb") as stream:
        data = stream.read(resolved_max_bytes + 1)
    truncated = len(data) > resolved_max_bytes
    # A preview can end inside a UTF-8 character. Only EOF requires a complete sequence.
    decoder = codecs.getincrementaldecoder("utf-8")()
    prefix = data[:resolved_max_bytes]
    content = decoder.decode(prefix, final=not truncated)
    if "\ufffd" in content:
        literal = "\ufffd".encode("utf-8")
        offset = prefix.index(literal)
        payload["encoding_evidence"] = {
            "literal_codepoint": "U+FFFD",
            "source_bytes_hex": prefix[offset:offset + len(literal)].hex(),
            "first_byte_offset": offset,
            "occurrences": content.count("\ufffd"),
            "note": "可见文本中的 U+FFFD 均来自文件原始字节，严格解码未插入替换字符。",
        }
    lines = content.splitlines()
    payload["truncated"] = truncated
    payload["requested_max_bytes"] = max_bytes
    payload["max_bytes"] = resolved_max_bytes
    payload["content"] = content
    payload["line_count"] = len(lines)
    payload["non_empty_line_count"] = len([line for line in lines if line.strip()])
    payload["content_complete"] = not truncated
    return payload


def _resolve_output_artifact_path(
    plan_dir: Path,
    output_root: Path,
    requested_path: Path,
) -> tuple[Path, dict[str, Any]]:
    artifact_path = (output_root / requested_path).resolve()
    if not is_relative_to(artifact_path, output_root):
        raise ValueError("产物路径必须位于当前 plan output 目录内。")
    if artifact_path.exists() and artifact_path.is_file():
        return artifact_path, {}

    fallback = _resolve_without_run_output_prefix(plan_dir, output_root, requested_path)
    if fallback is None:
        return artifact_path, {}
    fallback_path, stripped_path = fallback
    return fallback_path, {
        "mode": "stripped_run_output_prefix",
        "resolved_relative_path": str(stripped_path),
        "detail": (
            "请求路径包含本次 run 输出目录名前缀，但该类 action 产物写在 plan output 根目录下；"
            "已自动改用去掉 run 目录前缀后的产物路径。"
        ),
    }


def _resolve_without_run_output_prefix(
    plan_dir: Path,
    output_root: Path,
    requested_path: Path,
) -> tuple[Path, Path] | None:
    parts = requested_path.parts
    if len(parts) < 2:
        return None
    first = parts[0]
    run_dir = (output_root / first).resolve()
    latest_run_dir = find_latest_run_output(plan_dir)
    looks_like_run_dir = run_dir.is_dir() and ((run_dir / "run.log").exists() or (run_dir / "result.json").exists())
    if latest_run_dir is not None and first == latest_run_dir.name:
        looks_like_run_dir = True
    if not looks_like_run_dir:
        return None
    stripped_path = Path(*parts[1:])
    fallback_path = (output_root / stripped_path).resolve()
    if not is_relative_to(fallback_path, output_root):
        return None
    if not fallback_path.exists() or not fallback_path.is_file():
        return None
    return fallback_path, stripped_path


def read_json_if_exists(path: Path) -> Any | None:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def tail_lines(path: Path, count: int) -> list[str]:
    if count <= 0:
        return []
    return _read_tail(path, count)[0]


def _optional_tail(path: Path, count: int) -> tuple[list[str], bool | None]:
    try:
        return _read_tail(path, count)
    except FileNotFoundError:
        return [], None


def _read_tail(path: Path, count: int) -> tuple[list[str], bool]:
    """Count LF boundaries before decoding so Unicode field contents stay intact."""
    block_size = 8192
    blocks = []
    needed = count
    with path.open("rb") as file:
        position = file.seek(0, 2)
        if count <= 0 or not position:
            return [], bool(position)
        while position > 0 and needed > 0:
            read_size = min(block_size, position)
            position -= read_size
            file.seek(position)
            block = file.read(read_size)
            if not blocks and block.endswith(b"\n"):
                needed += 1  # A final terminator does not start a new record.
            needed -= block.count(b"\n")
            blocks.append(block)
    data = b"".join(reversed(blocks)).replace(b"\r\n", b"\n")
    lines = data.removesuffix(b"\n").split(b"\n")[-count:]
    return [line.decode("utf-8", errors="replace") for line in lines], needed <= 0


def read_text_preview(path: Path, *, max_bytes: int) -> tuple[str, bool]:
    if not path.exists():
        return "", False
    with path.open("rb") as file:
        data = file.read(max_bytes + 1)
    truncated = len(data) > max_bytes
    if truncated:
        data = data[:max_bytes]
    return data.decode("utf-8", errors="replace"), truncated


def clamp_count(count: int, *, max_count: int) -> int:
    return max(0, min(int(count), max_count))


def read_jsonl_tail(path: Path, count: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not path.exists():
        return events
    for line in tail_lines(path, count):
        value = _decode_record(line)
        if isinstance(value, dict):
            events.append(value)
        else:
            events.append({"value": value})
    return events
