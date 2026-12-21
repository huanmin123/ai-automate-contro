"""Static and post-render checks for extract.paged_table."""

from ai_automate_contro.engine.template import FULL_PLACEHOLDER_RE
from ai_automate_contro.plans.validation_field_helpers import FRAME_FIELDS, LOCATOR_FIELDS


def check_page_options(step: dict, *, rendered: bool) -> None:
    def deferred(value):
        return not rendered and isinstance(value, str) and FULL_PLACEHOLDER_RE.fullmatch(value)

    unsupported = (FRAME_FIELDS | LOCATOR_FIELDS | {
        "index", "row_selector", "row_index", "cell_selector", "header_selector",
        "header_index", "include_header",
    }).intersection(step)
    if unsupported:
        raise ValueError(f"extract.paged_table 仅按主文档表头定位，不支持：{sorted(unsupported)}")
    for key in ("headers", "next_selector", "expected_rows"):
        if key not in step:
            raise ValueError(f"extract.paged_table 缺少必填字段：{key}")
    headers = step["headers"]
    if not deferred(headers):
        if (not isinstance(headers, list) or not headers
                or any(not isinstance(h, str) or not h.strip() or h != h.strip() for h in headers)
                or len(set(headers)) != len(headers)):
            raise ValueError("extract.paged_table.headers 须为非空、无首尾空白且不重复的字符串列表")
    selector = step["next_selector"]
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError("extract.paged_table.next_selector 须为非空字符串")
    for key in ("expected_rows", "max_pages", "timeout_ms"):
        if key in step and not deferred(step[key]) and (type(step[key]) is not int or step[key] < 1):
            raise ValueError(f"extract.paged_table.{key} 须为正整数")
