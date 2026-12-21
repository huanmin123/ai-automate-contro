"""JSON checks shared by run evidence readers."""
import json
from typing import Any


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("JSON 包含重复字段")
    return data


def _invalid_number(value: str):
    raise ValueError(f"无效 JSON 数值 {value}")


def decode_evidence_json(content: str | bytes) -> Any:
    data = json.loads(content, object_pairs_hook=unique_fields, parse_constant=_invalid_number)
    # Reject exponent overflow and lone surrogates before rendering evidence.
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return data
