"""Read standard HTML pages in order, publishing only a confirmed full result."""

from time import monotonic

from ai_automate_contro.engine.table_snapshot import TABLE_SNAPSHOT
from ai_automate_contro.plans.paged_table import check_page_options


# Capture the table and navigation state in the same browser turn.
_READ = """(nodes, pinned) => {
    if (nodes.length !== 1) return {count: nodes.length};
    const next = nodes[0];
    if (pinned && pinned !== next) throw Error('下一页控件已替换');
    if (next.getRootNode() !== document || !next.checkVisibility({visibilityProperty:true, opacityProperty:true})
        || !next.getBoundingClientRect().width || !next.getBoundingClientRect().height)
        return {count: 0};
    const tables = (""" + TABLE_SNAPSHOT + """)([...document.querySelectorAll('table')]);
    return {count: 1, disabled: next.matches(':disabled, [aria-disabled="true" i]'), tables};
}"""


def _sample(locator, headers, pinned=None):
    state = locator.evaluate_all(_READ, pinned)
    if state["count"] > 1:
        raise ValueError("下一页控件不唯一")
    if not state["count"]:
        return None, "找不到唯一可见的下一页控件"
    tables = [t for t in state["tables"] if [h.strip() for h in t["headers"]] == headers]
    if len(tables) > 1:
        raise ValueError("存在多个相同表头的表格")
    if not tables:
        return None, "找不到指定有序表头"
    rows = tables[0]["rows"]
    if not rows or any(len(row) != len(headers) for row in rows):
        return None, "表格为空、结构不支持或列数不符"
    values = tuple(tuple(cell.strip() for cell in row) for row in rows)
    return (values, state["disabled"]), ""


def _wait_page(executor, page, locator, headers, previous, remaining, deadline):
    last = None
    consecutive = 0
    reason = "页面尚未稳定"
    while monotonic() < deadline:
        executor._raise_if_interrupted()
        sample, problem = _sample(locator, headers)
        if sample:
            rows, disabled = sample
            if rows == previous:
                problem = "翻页后表格内容没有变化"
            elif disabled and len(rows) < remaining:
                problem = "下一页已禁用但未达到预期行数"
            elif not disabled and len(rows) == remaining:
                problem = "已达到预期行数但下一页仍可用"
        if problem:
            reason = problem
            last = None
            consecutive = 0
        else:
            reason = "页面尚未稳定"
            consecutive = consecutive + 1 if last == sample else 1
            last = sample
            if consecutive == 3 and monotonic() < deadline:
                return sample
        if monotonic() + 0.1 >= deadline:
            break
        executor._wait_for_timeout(page, 100)
    raise TimeoutError(f"等待分页表格超时：{reason}")


def extract_pages(executor, step: dict) -> list[dict[str, str]]:
    check_page_options(step, rendered=True)
    page = executor._page(step)
    locator = page.locator(step["next_selector"])
    headers = step["headers"]
    expected = step["expected_rows"]
    limit = step.get("max_pages", 100)
    timeout = step.get("timeout_ms", 15000) / 1000
    deadline = monotonic() + timeout
    output = []
    seen = set()
    previous = None
    for index in range(1, limit + 1):
        rows, disabled = _wait_page(executor, page, locator, headers, previous,
                                    expected - len(output), deadline)
        if rows in seen:
            raise ValueError(f"第 {index} 页重复，停止翻页")
        if len(output) + len(rows) > expected:
            raise ValueError(f"第 {index} 页超过预期总行数 {expected}")
        seen.add(rows)
        previous = rows
        output.extend(dict(zip(headers, row, strict=True)) for row in rows)
        executor.state.logger.log("info", "paged table accepted", page=index, rows=len(rows), total=len(output))
        if disabled and len(output) == expected:
            return output
        if index == limit:
            raise ValueError(f"达到 max_pages={limit}，未确认全部数据")
        # Pin the checked control. A replacement must not receive a second click.
        deadline = monotonic() + timeout
        handles = locator.element_handles()
        try:
            if len(handles) != 1 or _sample(locator, headers, handles[0])[0] != (rows, False):
                raise ValueError("点击前表格或下一页控件已变化")
            executor._raise_if_interrupted()
            budget = int((deadline - monotonic()) * 1000)
            if budget <= 0:
                raise TimeoutError("点击下一页前已超时")
            handles[0].click(timeout=budget)
        finally:
            for handle in handles:
                handle.dispose()
