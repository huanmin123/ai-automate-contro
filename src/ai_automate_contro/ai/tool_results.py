"""Lossless, thread-scoped recall for large tool results in model history."""
from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any

from langchain_core.messages import BaseMessage, ToolMessage


_LOG = logging.getLogger(__name__)
_MIN_BYTES = 4096
_RECALL = "read_compression_archive"
_ROWS = {"grep_project_text": "matches", "read_project_file_slice": "lines"}
_ANALYSIS = {"analyze_latest_run_failure", "prepare_failure_debug_workspace"}
_SCHEMA = """CREATE TABLE IF NOT EXISTS tool_results (
    thread_id TEXT NOT NULL, result_id TEXT NOT NULL, content TEXT NOT NULL,
    PRIMARY KEY (thread_id, result_id)
) WITHOUT ROWID"""


def _database(project_root: Path) -> Path:
    return Path(project_root) / ".keygen" / "ai-tool-results.sqlite"


def _load(db: sqlite3.Connection, thread_id: str, result_id: str) -> str:
    row = db.execute("SELECT content FROM tool_results WHERE thread_id=? AND result_id=?",
                     (thread_id, result_id)).fetchone()
    if row is None:
        raise ValueError("当前线程没有该工具结果。")
    content = row[0]
    if not isinstance(content, str) or sha256(content.encode()).hexdigest() != result_id:
        raise ValueError("工具结果原文校验失败。")
    return content


def save_result_text(project_root: Path, thread_id: str, result_id: str, content: str) -> None:
    path = _database(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute(_SCHEMA)
        # Most turns reuse the same history. Do not request a write lock for an existing result.
        if db.execute("SELECT 1 FROM tool_results WHERE thread_id=? AND result_id=?",
                      (thread_id, result_id)).fetchone() is None:
            db.execute("INSERT INTO tool_results VALUES (?, ?, ?) ON CONFLICT(thread_id, result_id) DO NOTHING",
                       (thread_id, result_id, content))
        if _load(db, thread_id, result_id) != content:
            raise ValueError("工具结果标识冲突。")


def read_tool_result(
    project_root: Path, thread_id: str, result_id: str, offset: int, limit: int,
) -> dict[str, Any]:
    if len(result_id) != 64 or any(c not in "0123456789abcdef" for c in result_id):
        raise ValueError("result_id 必须是完整的小写 SHA-256 标识。")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 4096:
        raise ValueError("offset 必须是非负整数，limit 必须是 1 到 4096 的整数。")
    path = _database(project_root)
    if not path.exists():
        raise FileNotFoundError("工具结果库不存在。")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        content = _load(db, thread_id, result_id)
    if offset > len(content):
        raise ValueError("offset 超过工具原文长度。")
    end = min(len(content), offset + limit)
    return {
        "ok": True, "mode": "tool_result", "result_id": result_id, "offset": offset,
        "next_offset": end if end < len(content) else None, "total_chars": len(content),
        "text": content[offset:end],
    }


def _omit_fields(name: str, payload: dict) -> list[str]:
    if name in _ROWS:
        field = _ROWS[name]
        rows = payload.get(field)
        if isinstance(rows, list) and len(rows) > 2:
            payload[field] = rows[:2]
            return [field + "[2:]"]
    elif name in _ANALYSIS:
        nested = name == "prepare_failure_debug_workspace"
        analysis = payload.get("analysis") if nested else payload
        if isinstance(analysis, dict) and analysis.get("ok") is True:
            omitted = []
            for key in ("log_tail", "events_tail", "report", "variable_snapshots"):
                if key in analysis:
                    del analysis[key]
                    omitted.append(("analysis." if nested else "") + key)
            return omitted
    return []


def _fold(message: ToolMessage, project_root: Path, thread_id: str) -> ToolMessage:
    raw = message.content
    if (message.status != "success" or not isinstance(raw, str)
            or message.name not in _ROWS and message.name not in _ANALYSIS and message.name != _RECALL):
        return message
    encoded = raw.encode()
    if len(encoded) < _MIN_BYTES:
        return message
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("ok") is not True or "_folded" in payload:
        return message
    if message.name == _RECALL:
        if payload.get("mode") != "tool_result" or not isinstance(payload.get("text"), str):
            return message
        # A page always refers back to the original, never to another page.
        result_id = payload["result_id"]
        offset = payload["offset"]
        limit = len(payload["text"])
        if read_tool_result(project_root, thread_id, result_id, offset, limit) != payload:
            raise ValueError("回读页与存档内容不一致。")
        del payload["text"]
        omitted = ["text"]
    else:
        omitted = _omit_fields(message.name, payload)
        if not omitted:
            return message
        result_id = sha256(encoded).hexdigest()
        offset, limit = 0, 2048
    payload["_folded"] = {
        "tool": _RECALL, "omitted": omitted, "original_bytes": len(encoded),
        "arguments": {"mode": "tool_result", "result_id": result_id, "offset": offset, "limit": limit},
    }
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode()) >= len(encoded):
        return message
    if message.name != _RECALL:
        save_result_text(project_root, thread_id, result_id, raw)
    return message.model_copy(update={"content": compact})


def fold_tool_results(messages: list[BaseMessage], *, project_root: Path, thread_id: str) -> list[BaseMessage]:
    """Keep the most recent tool batch verbatim. Never mutate graph messages."""
    view = list(messages)
    if not thread_id.strip():
        return view
    end = len(view)
    while end and isinstance(view[end - 1], ToolMessage):
        end -= 1
    for i in range(end):
        message = view[i]
        if isinstance(message, ToolMessage):
            try:
                view[i] = _fold(message, project_root, thread_id)
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RecursionError):
                _LOG.warning("无法折叠工具结果，保留原消息 %s", message.name, exc_info=True)
    return view
