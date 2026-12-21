from __future__ import annotations

import re
from collections import Counter
from typing import Any

from playwright.sync_api import Page


# Keep Playwright's table order for :nth-match, including skipped tables.
_SNAPSHOT = """tables => tables.flatMap((table, index) => {
    if (!(table instanceof HTMLTableElement) || table.getRootNode() !== document ||
        table.parentElement?.closest('table')) return [];
    const heads = table.querySelectorAll(':scope > thead > tr');
    const rows = [...table.querySelectorAll(':scope > tbody > tr')];
    const cells = row => [...row.cells].map(cell => cell.innerText);
    const validRow = (row, tag) => [...row.cells].every(cell =>
        cell.tagName === tag && cell.colSpan === 1 && cell.rowSpan === 1);
    const valid = !table.querySelector('table, tfoot') &&
        table.querySelectorAll(':scope > thead').length === 1 &&
        heads.length === 1 && validRow(heads[0], 'TH') &&
        rows.length > 0 && rows.every(row => validRow(row, 'TD')) &&
        table.rows.length === rows.length + 1;
    return [{id: table.id, position: index + 1, headers: [...heads].flatMap(cells),
             rows: valid ? rows.map(cells) : []}];
})"""


def scan_tables(page: Page) -> list[dict[str, Any]]:
    snapshots = page.locator("table").evaluate_all(_SNAPSHOT)
    keys = [tuple(text.strip() for text in item["headers"]) for item in snapshots]
    # A malformed body must still make another table with the same headers ambiguous.
    counts = Counter(keys)
    tables = []
    for item, headers in zip(snapshots, keys):
        if not headers or counts[headers] != 1 or len(set(headers)) != len(headers):
            continue
        if any(not name or "{{" in name for name in headers):
            continue
        rows = item["rows"]
        if not rows or any(len(row) != len(headers) for row in rows):
            continue
        selector = f":nth-match(table, {item['position']})"
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", item["id"]):
            by_id = f"#{item['id']}"
            if page.locator(by_id).count() == 1:
                selector = by_id
        tables.append({
            "selector": selector,
            "headers": list(headers),
            "rows": [dict(zip(headers, (value.strip() for value in row))) for row in rows],
        })
    return tables


def table_steps(table: dict[str, Any]) -> list[dict[str, Any]]:
    selector = table["selector"]
    headers = table["headers"]
    head = f"{selector} > thead > tr > th"
    rows = f"{selector} > tbody > tr"
    check = {"action": "assert", "browser": "demo"}
    return [
        {**check, "type": "count", "selector": selector, "expected": 1},
        {**check, "type": "count", "selector": head, "expected": len(headers)},
        *(
            {**check, "type": "text", "selector": head, "index": index, "expected": name}
            for index, name in enumerate(headers)
        ),
        {**check, "type": "count", "selector": rows, "mode": "gte", "expected": 1},
        {
            "action": "extract", "browser": "demo", "type": "table",
            "header_selector": head, "row_selector": rows, "cell_selector": "td",
            "include_header": True, "output": {"as": "table_rows"},
        },
        {"action": "write", "type": "json", "path": "table.json", "value": "{{table_rows}}"},
    ]
