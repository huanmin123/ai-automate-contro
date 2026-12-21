"""Shared browser table snapshot used by discovery and paginated extraction."""

# Keep Playwright's table order for :nth-match, including skipped tables.
TABLE_SNAPSHOT = """tables => tables.flatMap((table, index) => {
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
