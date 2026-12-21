"""Rank library entries locally and suggest only explicitly supplied inputs."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re

from ai_automate_contro.app.agent_preflight import _scalar_type
from ai_automate_contro.engine.actions.control_flow import RESERVED_OUTPUT_VARIABLES
from ai_automate_contro.engine.executor import _build_builtin_variables
from ai_automate_contro.plans.loader import load_plan


_SEPARATOR = re.compile(r"[\s,，;；。]+")
_KEY = re.compile(r"([\w.-]+?)\s*[=:：为]\s*")
_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’"}


def _split(query: str) -> tuple[str, list[tuple[str, str | None]]]:
    words, pairs = [], []
    pos = 0
    unquoted = False
    while pos < len(query):
        separator = _SEPARATOR.match(query, pos)
        if separator:
            if not separator[0].isspace():
                unquoted = False
            pos = separator.end()
            continue
        key = _KEY.match(query, pos)
        if key:
            pos = key.end()
            if query[pos - 1].isspace() and _KEY.match(query, pos):
                pairs.append((key[1], None))
                continue
        close = _QUOTES.get(query[pos:pos + 1]) if key else None
        if close:
            end = query.find(close, pos + 1)
            if end == -1:
                pairs.append((key[1], None))
                break
            end += 1
        else:
            end = pos
        boundary = _SEPARATOR.search(query, end)
        stop = boundary.start() if boundary else len(query)
        if not key:
            if unquoted:
                # A space may belong to this value. Never rank by the leftover
                # text or suggest a truncated input.
                pairs[-1] = (pairs[-1][0], None)
            else:
                words.append(query[pos:stop])
        else:
            raw = query[pos:stop]
            unquoted = not close
            if not raw or (close and end != stop) or (unquoted and "=" in raw):
                raw = None
            pairs.append((key[1], raw))
        pos = stop
    return " ".join(words).casefold(), pairs


def _rank(plan: dict, phrase: str) -> tuple[int, list[str]]:
    score, reasons = 0, []
    for index, field in enumerate((plan["name"], *plan["tags"])):
        text = field.strip().casefold()
        if not text:
            continue
        label = "名称" if not index else "标签"
        if text == phrase:
            points = 100 if not index else 80
        elif text in phrase or phrase in text:
            points = 50 if not index else 40
        else:
            common = _terms(text) & _terms(phrase)
            points = min(30, 5 * len(common))
        if points:
            score += points
            reasons.append(f"{label}匹配 {field} (+{points})")
    return score, reasons


def _terms(text: str) -> set[str]:
    terms = set(re.findall(r"[a-z0-9]+", text))
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(run[i:i + 2] for i in range(len(run) - 1))
    return terms


def _inputs(path: Path, pairs: list[tuple[str, str | None]]) -> tuple[dict, list[str]]:
    declared = load_plan(path).get("variables", {})
    if not isinstance(declared, dict):
        return {}, ["主计划 variables 必须是 JSON 对象"]
    package = path.parent
    builtins = _build_builtin_variables(package, package, package / "output", {}, {}, {})
    variables, issues = {}, []
    counts = Counter(key for key, _ in pairs)
    for key, raw in dict(pairs).items():
        if counts[key] > 1:
            issues.append(f"重复赋值：{key}")
        elif key in builtins or key in RESERVED_OUTPUT_VARIABLES:
            issues.append(f"禁止覆盖运行时内置变量：{key}")
        elif key not in declared:
            issues.append(f"主计划未声明变量：{key}")
        elif raw is None or "{{" in raw or "}}" in raw:
            issues.append(f"缺值、格式错误或模板：{key}")
        else:
            try:
                expected = _scalar_type(declared[key])
                if raw[0] in _QUOTES:
                    value = raw[1:-1]
                elif expected == "string":
                    value = raw
                elif raw.casefold() in ("true", "false") or re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", raw):
                    value = json.loads(raw.casefold())
                else:
                    raise ValueError
                if _scalar_type(value) != expected:
                    raise ValueError
            except ValueError:
                issues.append(f"变量类型不匹配：{key}")
            else:
                variables[key] = value
    return variables, issues


def match_plans(plans: list[dict], paths: dict[str, Path], query: str) -> dict:
    phrase, pairs = _split(query)
    matches = []
    if phrase:
        for plan in plans:
            score, reasons = _rank(plan, phrase)
            if score:
                plan_id = plan["plan_id"]
                variables, issues = _inputs(paths[plan_id], pairs)
                matches.append(dict(plan_id=plan_id, name=plan["name"], score=score,
                                    reasons=reasons, variables=variables, issues=issues))
    matches.sort(key=lambda item: item["score"], reverse=True)
    selected = None
    if matches and not matches[0]["issues"]:
        if len(matches) == 1 or matches[0]["score"] > matches[1]["score"]:
            selected = matches[0]["plan_id"]
    return dict(matches=matches, selected_id=selected)
