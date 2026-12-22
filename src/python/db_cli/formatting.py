"""psql-inspired plain-text rendering for protocol results and errors."""

from __future__ import annotations

import unicodedata
from typing import Any, TextIO


def display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _cell(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return (
            value.replace("\r", "\\r")
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )
    return str(value)


def render_table(
    columns: list[dict[str, Any]],
    rows: list[list[Any]],
    *,
    truncated: bool = False,
) -> str:
    if not columns:
        return "\n".join(" | ".join(_cell(v) for v in row) for row in rows)
    headers = [str(column.get("name", "")) for column in columns]
    matrix = [[_cell(value) for value in row] for row in rows]
    widths = [
        max(
            [display_width(_cell(headers[index]))]
            + [display_width(row[index]) for row in matrix if index < len(row)]
        )
        for index in range(len(headers))
    ]
    lines = [
        " | ".join(pad(_cell(headers[i]), widths[i]) for i in range(len(headers))),
        "-+-".join("-" * width for width in widths),
    ]
    for row in matrix:
        lines.append(
            " | ".join(pad(row[i] if i < len(row) else "", widths[i]) for i in range(len(headers)))
        )
    return "\n".join(lines)


_SIMPLE_TAGS = {
    "BEGIN": "BEGIN",
    "START": "START TRANSACTION",
    "COMMIT": "COMMIT",
    "END": "COMMIT",
    "ROLLBACK": "ROLLBACK",
    "CREATE": "CREATE",
    "DROP": "DROP",
    "ALTER": "ALTER",
}


def command_tag(sql: str | None, affected_rows: int | None) -> str:
    if sql:
        words = sql.lstrip().split()
        if words:
            first = words[0].rstrip(";").upper()
            second = words[1].rstrip(";").upper() if len(words) > 1 else ""
            if first in ("INSERT", "UPDATE", "DELETE"):
                count = affected_rows if affected_rows is not None else 0
                if first == "INSERT":
                    return f"INSERT 0 {count}"
                return f"{first} {count}"
            if first == "CREATE" and second:
                if second == "UNIQUE" and len(words) > 2:
                    return f"CREATE {words[2].rstrip(';').upper()}"
                return f"CREATE {second}"
            if first == "DROP" and second:
                return f"DROP {second}"
            if first in _SIMPLE_TAGS:
                return _SIMPLE_TAGS[first]
    if affected_rows is not None:
        return f"{affected_rows} row(s) affected"
    return "OK"


def format_result(
    result: dict[str, Any],
    *,
    sql: str | None = None,
) -> str:
    lines: list[str] = []
    if result.get("kind") == "rows":
        columns = result.get("columns") or []
        rows = result.get("rows") or []
        table = render_table(columns, rows, truncated=bool(result.get("truncated")))
        if table:
            lines.append(table)
        count = len(rows)
        lines.append(f"({count} row{'s' if count != 1 else ''})")
        affected = result.get("affected_rows")
        if affected is not None:
            lines.append(command_tag(sql, affected))
        if result.get("truncated"):
            lines.append(
                "NOTICE:  result truncated by max_rows; additional rows were not returned"
            )
    else:
        lines.append(command_tag(sql, result.get("affected_rows")))
    return "\n".join(lines) + "\n"


def format_error(error: dict[str, Any], *, status: int | None = None) -> str:
    lines = [f"ERROR:  {error.get('message', 'unknown error')}"]
    sqlstate = error.get("sqlstate")
    if sqlstate:
        lines.append(f"SQLSTATE: {sqlstate}")
    code = error.get("code")
    if code:
        lines.append(f"CODE: {code}")
    tx_state = error.get("tx_state")
    if tx_state:
        lines.append(f"TX_STATE: {tx_state}")
    if error.get("statement_index") is not None:
        lines.append(f"STATEMENT_INDEX: {error['statement_index']}")
    if status is not None:
        lines.append(f"HTTP_STATUS: {status}")
    return "\n".join(lines) + "\n"


def write_result(result: dict[str, Any], out: TextIO, *, sql: str | None = None) -> None:
    out.write(format_result(result, sql=sql))
    out.flush()
