"""Bind an acceptance check to one native JSON export in the same run."""
from __future__ import annotations

from hashlib import sha256
import json
import os
import re


def validate_export(spec):
    fields = {"path", "rows", "id", "amount", "total", "prefix"}
    if (not isinstance(spec, dict) or set(spec) != fields
            or not all(isinstance(v, str) and (v.strip() or k == "prefix") for k, v in spec.items())):
        raise ValueError("export_check 需要 path、rows、id、amount、total 和 prefix 字符串")
    validate_filename(spec["path"])


def validate_filename(name):
    if (not re.fullmatch(r"[\w-][\w.-]*\.json", name)
            or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", name.split(".")[0])):
        raise ValueError("export_check.path 必须是普通 JSON 文件名")


class ExportEvidence:
    def __init__(self, entry, spec):
        self.path = entry.parent / "output" / "json" / spec["path"]
        self.run = None
        self.digest = None
        self.issue = ""

    def _read(self):
        if self.path.resolve(strict=True) != self.path or not self.path.is_file():
            raise ValueError("导出路径不是包内普通文件")
        return self.path.read_bytes()

    def written(self, run, path, value, indent):
        # Observation must never turn a successful write into an execution failure.
        if path != self.path:
            return
        try:
            if self.run is not None:
                raise ValueError("本次多次写入目标 JSON")
            self.run = run
            raw = self._read()
            expected = json.dumps(value, ensure_ascii=False, indent=indent, allow_nan=False)
            if raw != expected.replace("\n", os.linesep).encode("utf8"):
                raise ValueError("导出字节与写入内容不符")
            self.digest = sha256(raw).hexdigest()
        except Exception as exc:
            self.issue = str(exc) or type(exc).__name__

    def verify(self, directory):
        if self.issue:
            raise ValueError(self.issue)
        if self.run != directory or not self.digest:
            raise ValueError("缺少本次运行的 JSON 写入证据")
        raw = self._read()
        if sha256(raw).hexdigest() != self.digest:
            raise ValueError("导出文件在写入后已变化")
        return raw


def _amount(text, prefix=""):
    if not isinstance(text, str) or not text.startswith(prefix) or not re.fullmatch("[0-9]+", text[len(prefix):]):
        raise ValueError("金额或总额文本格式不符")
    return int(text[len(prefix):])


def _index(rows):
    index = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"id", "amount"}
                or not isinstance(row["id"], str) or not row["id"].strip()
                or type(row["amount"]) is not int or row["amount"] < 0):
            raise ValueError("账户行需要非空 ID 和非负整数金额")
        index[row["id"]] = row["amount"]
    return index


def compare_export(page, data, prefix):
    """Validate all evidence before attributing any discrepancy to the business result."""
    if not page or not page["rows"] or not page["complete"]:
        raise ValueError("未取得完整可见行、唯一单元格或页面总额")
    if (not isinstance(data, dict) or set(data) != {"rows", "row_sum", "total_text"}
            or not isinstance(data["rows"], list) or type(data["row_sum"]) is not int or data["row_sum"] < 0):
        raise ValueError("导出需要 rows 数组、非负整数 row_sum 和 total_text")
    visible = _index([dict(id=r["id"], amount=_amount(r["amount"])) for r in page["rows"]])
    exported = _index(data["rows"])
    total = _amount(page["total_text"], prefix)
    _amount(data["total_text"], prefix)
    if len(visible) != len(page["rows"]) or len(exported) != len(data["rows"]):
        return "页面或导出存在重复 ID"
    if visible.keys() != exported.keys():
        return "页面与导出 ID 集合不符"
    if visible != exported:
        return "同一 ID 的页面金额与导出金额不符"
    if sum(exported.values()) != data["row_sum"]:
        return "导出 row_sum 与逐行求和不符"
    if sum(visible.values()) != total:
        return "页面总额与逐行求和不符"
    if page["total_text"] != data["total_text"]:
        return "导出总额与页面原文不符"
    return ""
