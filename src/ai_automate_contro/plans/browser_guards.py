"""Shared literal and post-render checks for browser downloads and challenges."""

from __future__ import annotations

import re
from typing import Any

from ai_automate_contro.engine.template import FULL_PLACEHOLDER_RE, PLACEHOLDER_RE


def _deferred(value: Any, rendered: bool, *, string: bool = False) -> bool:
    pattern = PLACEHOLDER_RE if string else FULL_PLACEHOLDER_RE
    return not rendered and isinstance(value, str) and pattern.search(value) is not None


def check_download_options(step: dict[str, Any], *, rendered: bool) -> None:
    minimum = step.get("min_bytes", 1)
    if not _deferred(minimum, rendered) and (type(minimum) is not int or minimum < 0):
        raise ValueError("event.download.min_bytes 必须是非负整数")
    if "expected_sha256" in step:
        digest = step["expected_sha256"]
        if not _deferred(digest, rendered, string=True) and (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
        ):
            raise ValueError("event.download.expected_sha256 必须是 64 位十六进制字符串")


def check_challenge_options(step: dict[str, Any], *, rendered: bool) -> None:
    mode = step.get("on_match", "report")
    if not _deferred(mode, rendered, string=True) and mode not in ("report", "fail"):
        raise ValueError("detect_challenge.on_match 必须是 report 或 fail")
    rules = step.get("rules")
    if _deferred(rules, rendered):
        return
    if not isinstance(rules, list) or not rules:
        raise ValueError("detect_challenge.rules 必须是非空数组")
    for position, rule in enumerate(rules):
        if _deferred(rule, rendered):
            continue
        path = f"detect_challenge.rules[{position}]"
        if not isinstance(rule, dict):
            raise ValueError(f"{path} 必须是对象")
        kind = rule.get("type", "selector_visible")
        if _deferred(kind, rendered, string=True):
            continue
        if kind in ("selector_visible", "selector_exists"):
            required = ("selector",)
        elif kind == "text_contains":
            required = ("text", "selector") if "selector" in rule else ("text",)
        elif kind == "url_contains":
            required = ("value",)
        else:
            raise ValueError(f"{path}.type 不支持的规则类型：{kind}")
        for field in required:
            if field not in rule:
                raise ValueError(f"{path} 缺少 {field}")
            if field == "selector" and (not isinstance(rule[field], str) or not rule[field].strip()):
                raise ValueError(f"{path}.selector 必须是非空字符串")
        if kind == "selector_visible" and "index" in rule:
            index = rule["index"]
            if not _deferred(index, rendered, string=True):
                try:
                    int(index)
                except (ValueError, TypeError, OverflowError) as exc:
                    raise ValueError(f"{path}.index 无法转换为整数") from exc
