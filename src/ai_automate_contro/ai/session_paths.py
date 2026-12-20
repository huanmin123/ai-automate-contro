"""Shared on-disk locations for attachments and compression archives."""

from __future__ import annotations

import re
from pathlib import Path


def sanitize_thread_id(value: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    sanitized = sanitized.strip(".-")
    return sanitized or "default"


def session_root(project_root: Path, thread_id: str) -> Path:
    return project_root / ".keygen" / "ai-terminal-sessions" / sanitize_thread_id(thread_id)
