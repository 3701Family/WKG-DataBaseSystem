"""Encode SQL execution results into the HTTP/JSON protocol shape."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from db_service.sql.coercion import (
    format_decimal,
    format_timestamp_naive,
    format_timestamp_utc,
)

_MAX_SAFE_INT = 9_007_199_254_740_991


@dataclass(frozen=True)
class OutputColumn:
    name: str
    type_code: str
    type_name: str | None


@dataclass
class ExecutionResult:
    kind: str  # "rows" or "command"
    columns: list[OutputColumn] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    affected_rows: int | None = None


def encode_value(value: Any, type_code: str) -> Any:
    if value is None:
        return None
    if type_code == "BOOL":
        return bool(value)
    if type_code == "INT":
        number = int(value)
        if -_MAX_SAFE_INT <= number <= _MAX_SAFE_INT:
            return number
        return str(number)
    if type_code == "DECIMAL":
        if not isinstance(value, Decimal):
            value = Decimal(value)
        return format_decimal(value)
    if type_code == "TEXT":
        return str(value)
    if type_code == "DATE":
        return value.isoformat()
    if type_code == "TIMESTAMP":
        return format_timestamp_utc(value)
    if type_code == "TIMESTAMP_NTZ":
        return format_timestamp_naive(value)
    if type_code == "BYTES":
        return base64.b64encode(bytes(value)).decode("ascii")
    # Output types are resolved to one of the eight codes before encoding.
    raise ValueError(f"unknown type_code for encoding: {type_code!r}")


def encode_result(
    result: ExecutionResult,
    *,
    max_rows: int,
    include_tx_state: bool = False,
    tx_state: str | None = None,
) -> dict:
    if result.kind == "command":
        payload: dict[str, Any] = {
            "kind": "command",
            "columns": [],
            "rows": [],
            "affected_rows": result.affected_rows,
            "truncated": False,
        }
    else:
        columns = [
            {
                "name": column.name,
                "type_code": column.type_code,
                "type_name": column.type_name,
            }
            for column in result.columns
        ]
        truncated = len(result.rows) > max_rows
        selected = result.rows[:max_rows]
        rows = [
            [
                encode_value(value, column.type_code)
                for value, column in zip(row, result.columns)
            ]
            for row in selected
        ]
        payload = {
            "kind": "rows",
            "columns": columns,
            "rows": rows,
            "affected_rows": result.affected_rows,
            "truncated": truncated,
        }
    if include_tx_state:
        payload["tx_state"] = tx_state
    return payload
