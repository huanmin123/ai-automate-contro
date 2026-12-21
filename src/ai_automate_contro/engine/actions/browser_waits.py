from __future__ import annotations

from typing import Any


def wait(executor: Any, step: dict[str, Any]) -> None:
    wait_type = step.get("type", "time")
    if wait_type == "time":
        if any(field in step for field in ("selector", "url", "text", "expected")):
            raise ValueError("wait 带 selector/url/text/expected 时必须显式设置非 time 的 type。")
        executor._wait_for_timeout(executor._page(step), int(float(step.get("seconds", 1)) * 1000))
        return
    if wait_type == "selector":
        _wait_for_selector(executor, step)
        return
    if wait_type == "url":
        executor._page(step).wait_for_url(step["url"])
        return
    if wait_type == "text":
        _wait_for_text(executor, step)
        return
    if wait_type == "count":
        _wait_for_count(executor, step)
        return
    if wait_type == "load_state":
        executor._page(step).wait_for_load_state(step["state"])
        return
    if wait_type == "element_state":
        executor._locator(step).wait_for(state=step["state"])
        return
    if wait_type == "function":
        target_page = executor._page(step)
        if "arg" in step:
            target_page.wait_for_function(step["js"], arg=step["arg"], timeout=int(step.get("timeout_ms", 15_000)))
        else:
            target_page.wait_for_function(step["js"], timeout=int(step.get("timeout_ms", 15_000)))
        return
    raise ValueError(f"不支持的 wait type：{wait_type}")


def _wait_for_selector(executor: Any, step: dict[str, Any]) -> None:
    selector = step["selector"]
    state = step.get("state", "visible")
    executor._locator_for_selector(step, selector).wait_for(state=state)


def _wait_for_text(executor: Any, step: dict[str, Any]) -> None:
    locator = executor._locator(step)
    expected = str(step["text"])
    mode = step.get("mode", "contains")
    baseline = _text_baseline(step)
    locator.wait_for(state=step.get("state", "visible"))
    target_page = executor._page(step)
    timeout_ms = int(step.get("timeout_ms", 15_000))
    start = target_page.evaluate("Date.now()")
    actual = ""
    while True:
        actual = locator.inner_text()
        if actual.strip() != baseline and mode == "contains" and expected in actual:
            return
        if actual.strip() != baseline and mode == "equals" and actual.strip() == expected:
            return
        now = target_page.evaluate("Date.now()")
        if int(now) - int(start) >= timeout_ms:
            reason = "" if baseline is None else f"，different_from={baseline!r}，" + (
                "文本仍等于基线" if actual.strip() == baseline else "不匹配期望")
            raise AssertionError(f"wait_for_text 失败。mode={mode}，expected={expected!r}，actual={actual!r}{reason}")
        executor._wait_for_timeout(target_page, 200)


def _wait_for_count(executor: Any, step: dict[str, Any]) -> None:
    selector = step["selector"]
    expected = int(step["expected"])
    mode = step.get("mode", "equals")
    baseline = _count_baseline(step)
    target_page = executor._page(step)
    timeout_ms = int(step.get("timeout_ms", 15_000))
    start = target_page.evaluate("Date.now()")
    while True:
        actual = executor._locator_for_selector(step, selector, index_field="count_index").count()
        if actual != baseline and mode == "equals" and actual == expected:
            return
        if actual != baseline and mode == "gte" and actual >= expected:
            return
        if actual != baseline and mode == "lte" and actual <= expected:
            return
        now = target_page.evaluate("Date.now()")
        if int(now) - int(start) >= timeout_ms:
            reason = "" if baseline is None else f"，different_from={baseline}，" + (
                "数量仍等于基线" if actual == baseline else "不匹配期望")
            raise AssertionError(f"wait_for_count 失败。mode={mode}，expected={expected}，actual={actual}{reason}")
        executor._wait_for_timeout(target_page, 200)


_NO_BASELINE = object()


def _different_from_value(step: dict[str, Any]) -> Any:
    # 未提供或渲染为空时返回 _NO_BASELINE；渲染出的 None 是类型错误，不能当成未提供。
    if "different_from" not in step:
        return _NO_BASELINE
    value = step["different_from"]
    if isinstance(value, str) and not value.strip():
        return _NO_BASELINE
    return value


def _text_baseline(step: dict[str, Any]) -> str | None:
    value = _different_from_value(step)
    if value is _NO_BASELINE:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"wait.different_from 必须是字符串或数字，实际类型为 {type(value).__name__}。")
    return str(value).strip()


def _count_baseline(step: dict[str, Any]) -> int | None:
    value = _different_from_value(step)
    if value is _NO_BASELINE:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"wait.different_from 必须是能转换为整数的值，实际类型为 {type(value).__name__}。")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"wait.different_from 必须是能转换为整数的值，实际值为 {value!r}。") from None
