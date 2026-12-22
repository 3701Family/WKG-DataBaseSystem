"""Value input parsing, explicit casts and SQL type constraints.

All values crossing the SQL/storage boundary are validated here so that the
storage gateway only receives exact Python types: ``bool`` for BOOL,
``int`` for INT, finite ``Decimal`` for DECIMAL, ``str`` for TEXT,
``date`` for DATE, aware UTC ``datetime`` for TIMESTAMP, naive ``datetime``
for TIMESTAMP_NTZ and ``bytes`` for BYTES.
"""

from __future__ import annotations

import base64
import binascii
import calendar
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any

from db_service.common.errors import SqlError
from db_service.sql import sql_errors
from db_service.sql.type_system import (
    SqlType,
    decimal_from_text,
    int_bounds,
)

STRING_DATA_RIGHT_TRUNCATION = "22001"
CANNOT_CAST = "42846"

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

_INT_RE = re.compile(r"^[+-]?\d+$")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,6}))?([Zz]|[+-]\d{2}:\d{2})$"
)
_NTZ_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,6}))?$"
)


def _bad_input(target_name: str, text: Any) -> SqlError:
    return SqlError(
        sql_errors.INVALID_TEXT_REPRESENTATION,
        f'invalid input syntax for type {target_name}: "{text}"',
    )


def _out_of_range(target_name: str, text: Any) -> SqlError:
    return SqlError(
        sql_errors.NUMERIC_VALUE_OUT_OF_RANGE,
        f"value out of range for type {target_name}: {text!r}",
    )


def _require_type(value: Any, target: SqlType) -> None:
    ok = {
        "BOOL": type(value) is bool,
        "INT": type(value) is int,
        "DECIMAL": isinstance(value, Decimal),
        "TEXT": type(value) is str,
        "DATE": isinstance(value, date) and not isinstance(value, datetime),
        "TIMESTAMP": isinstance(value, datetime),
        "TIMESTAMP_NTZ": isinstance(value, datetime),
        "BYTES": type(value) is bytes,
    }.get(target.code, False)
    if not ok:
        raise SqlError(
            sql_errors.DATATYPE_MISMATCH,
            f"value of type {type(value).__name__} does not match SQL type {target.type_name}",
        )


def apply_type_constraints(value: Any, target: SqlType) -> Any:
    """Validate and normalize a typed value against its SQL type."""

    if value is None:
        return None
    _require_type(value, target)
    if target.code == "INT":
        if value < _INT64_MIN or value > _INT64_MAX:
            raise _out_of_range(target.type_name, value)
        if target.int_bits:
            low, high = int_bounds(target.int_bits)
            if value < low or value > high:
                raise _out_of_range(target.type_name, value)
        return value
    if target.code == "DECIMAL":
        if not value.is_finite():
            raise SqlError(
                sql_errors.INVALID_TEXT_REPRESENTATION,
                "non-finite numeric values are not accepted",
            )
        if target.precision is None:
            return value
        scale = target.scale if target.scale is not None else 0
        precision = target.precision
        digits = len(value.as_tuple().digits)
        with localcontext() as ctx:
            ctx.prec = max(50, digits + abs(value.adjusted()) + scale + 10)
            try:
                quantum = Decimal(1).scaleb(-scale)
                rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
            except InvalidOperation as exc:
                raise _out_of_range(target.type_name, value) from exc
        if rounded == 0:
            rounded = abs(rounded)  # normalize -0.00 to 0.00
        else:
            integer_digits = rounded.adjusted() + 1
            if integer_digits > precision - scale:
                raise _out_of_range(target.type_name, value)
        return rounded
    if target.code == "TEXT":
        if target.length is not None and len(value) > target.length:
            raise SqlError(
                STRING_DATA_RIGHT_TRUNCATION,
                f"value too long for type {target.type_name}",
            )
        return value
    if target.code == "TIMESTAMP":
        if value.tzinfo is None or value.utcoffset() is None:
            raise SqlError(
                sql_errors.DATATYPE_MISMATCH,
                "TIMESTAMP WITH TIME ZONE requires a timezone-aware datetime",
            )
        try:
            normalized = value.astimezone(timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise SqlError(
                sql_errors.DATETIME_FIELD_OVERFLOW,
                "timestamp value is outside the supported range",
            ) from exc
        return normalized
    if target.code == "TIMESTAMP_NTZ":
        if value.tzinfo is not None:
            raise SqlError(
                sql_errors.DATATYPE_MISMATCH,
                "TIMESTAMP WITHOUT TIME ZONE requires a naive datetime",
            )
        return value
    if target.code in ("BOOL", "DATE", "BYTES"):
        return value
    raise SqlError(
        sql_errors.FEATURE_NOT_SUPPORTED,
        f"SQL type {target.type_name} is not supported",
    )


def format_decimal(value: Decimal) -> str:
    """Fixed-point decimal text without binary floating point."""

    text = format(value, "f")
    if value == 0 and text.startswith("-"):
        text = text[1:]
    return text


def format_timestamp_utc(value: datetime) -> str:
    normalized = value.astimezone(timezone.utc)
    base = (
        f"{normalized.year:04d}-{normalized.month:02d}-{normalized.day:02d}"
        f"T{normalized.hour:02d}:{normalized.minute:02d}:{normalized.second:02d}"
    )
    if normalized.microsecond:
        fraction = f"{normalized.microsecond:06d}".rstrip("0")
        return f"{base}.{fraction}Z"
    return base + "Z"


def format_timestamp_naive(value: datetime) -> str:
    base = (
        f"{value.year:04d}-{value.month:02d}-{value.day:02d}"
        f"T{value.hour:02d}:{value.minute:02d}:{value.second:02d}"
    )
    if value.microsecond:
        fraction = f"{value.microsecond:06d}".rstrip("0")
        return f"{base}.{fraction}"
    return base


def format_value_text(value: Any, source: SqlType) -> str:
    """Render a value as PostgreSQL-style text (used by explicit TEXT casts)."""

    if value is None:
        return ""
    code = source.code
    if code == "BOOL":
        return "true" if value else "false"
    if code == "INT":
        return str(value)
    if code == "DECIMAL":
        return format_decimal(value)
    if code == "TEXT":
        return value
    if code == "DATE":
        return value.isoformat()
    if code == "TIMESTAMP":
        return format_timestamp_utc(value)
    if code == "TIMESTAMP_NTZ":
        return format_timestamp_naive(value)
    if code == "BYTES":
        return "\\x" + value.hex()
    return str(value)


def input_string(text: str, target: SqlType) -> Any:
    """Parse a string in the context of an assignment/cast to ``target``."""

    code = target.code
    if code == "TEXT":
        return apply_type_constraints(text, target)
    stripped = text.strip()
    if code == "BOOL":
        lowered = stripped.lower()
        if lowered in ("true", "t", "yes", "y", "on", "1"):
            return True
        if lowered in ("false", "f", "no", "n", "off", "0"):
            return False
        raise _bad_input(target.type_name, text)
    if code == "INT":
        if not _INT_RE.match(stripped):
            raise _bad_input(target.type_name, text)
        try:
            number = int(stripped, 10)
        except ValueError as exc:  # pragma: no cover - regexp already limits
            raise _bad_input(target.type_name, text) from exc
        if number < _INT64_MIN or number > _INT64_MAX:
            raise _out_of_range(target.type_name, text)
        return apply_type_constraints(number, target)
    if code == "DECIMAL":
        if not stripped:
            raise _bad_input(target.type_name, text)
        value = decimal_from_text(stripped)
        return apply_type_constraints(value, target)
    if code == "DATE":
        match = _DATE_RE.match(stripped)
        if not match:
            raise SqlError(
                sql_errors.INVALID_DATETIME_FORMAT,
                f'invalid input syntax for type date: "{text}"',
            )
        year, month, day = (int(part) for part in match.groups())
        try:
            return date(year, month, day)
        except ValueError as exc:
            raise SqlError(
                sql_errors.DATETIME_FIELD_OVERFLOW,
                f'date/time field value out of range: "{text}"',
            ) from exc
    if code == "TIMESTAMP":
        match = _TS_RE.match(stripped)
        if not match:
            raise SqlError(
                sql_errors.INVALID_DATETIME_FORMAT,
                f'invalid input syntax for type timestamp with time zone: "{text}"',
            )
        year, month, day, hour, minute, second = (
            int(match.group(i)) for i in range(1, 7)
        )
        micro = int((match.group(7) or "").ljust(6, "0") or "0")
        zone_text = match.group(8)
        if zone_text in ("Z", "z"):
            zone = timezone.utc
        else:
            sign = 1 if zone_text[0] == "+" else -1
            offset_h = int(zone_text[1:3])
            offset_m = int(zone_text[4:6])
            if offset_h > 23 or offset_m > 59:
                raise SqlError(
                    sql_errors.INVALID_DATETIME_FORMAT,
                    f'invalid timezone offset in timestamp: "{text}"',
                )
            zone = timezone(sign * timedelta(hours=offset_h, minutes=offset_m))
        try:
            value = datetime(
                year, month, day, hour, minute, second, micro, tzinfo=zone
            )
        except ValueError as exc:
            raise SqlError(
                sql_errors.DATETIME_FIELD_OVERFLOW,
                f'date/time field value out of range: "{text}"',
            ) from exc
        return apply_type_constraints(value, target)
    if code == "TIMESTAMP_NTZ":
        match = _NTZ_RE.match(stripped)
        if not match:
            raise SqlError(
                sql_errors.INVALID_DATETIME_FORMAT,
                f'invalid input syntax for type timestamp without time zone: "{text}"',
            )
        year, month, day, hour, minute, second = (
            int(match.group(i)) for i in range(1, 7)
        )
        micro = int((match.group(7) or "").ljust(6, "0") or "0")
        try:
            value = datetime(year, month, day, hour, minute, second, micro)
        except ValueError as exc:
            raise SqlError(
                sql_errors.DATETIME_FIELD_OVERFLOW,
                f'date/time field value out of range: "{text}"',
            ) from exc
        return apply_type_constraints(value, target)
    if code == "BYTES":
        try:
            raw = text.encode("ascii")
            return base64.b64decode(raw, validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise _bad_input(target.type_name, text) from exc
    raise SqlError(
        sql_errors.FEATURE_NOT_SUPPORTED,
        f"SQL type {target.type_name} is not supported",
    )


def input_param(raw: Any, target: SqlType) -> Any:
    """Bind a scalar JSON value to a target SQL type."""

    if raw is None:
        return None
    code = target.code
    if code == "BOOL":
        if type(raw) is bool:
            return raw
        if type(raw) is str:
            return input_string(raw, target)
        raise _param_type_error(raw, target)
    if code == "INT":
        if type(raw) is bool:
            raise _param_type_error(raw, target)
        if type(raw) is int:
            return apply_type_constraints(raw, target)
        if type(raw) is str:
            return input_string(raw, target)
        raise _param_type_error(raw, target)
    if code == "DECIMAL":
        # JSON numbers (including integers) are deliberately rejected for
        # DECIMAL parameters: only an exact decimal string is accepted.
        if type(raw) is str:
            return input_string(raw, target)
        raise SqlError(
            sql_errors.DATATYPE_MISMATCH,
            "DECIMAL parameters must be passed as JSON strings, not JSON numbers",
        )
    if code == "TEXT":
        if type(raw) is str:
            return apply_type_constraints(raw, target)
        raise _param_type_error(raw, target)
    if code in ("DATE", "TIMESTAMP", "TIMESTAMP_NTZ", "BYTES"):
        if type(raw) is str:
            return input_string(raw, target)
        raise _param_type_error(raw, target)
    raise SqlError(
        sql_errors.FEATURE_NOT_SUPPORTED,
        f"SQL type {target.type_name} is not supported",
    )


def _param_type_error(raw: Any, target: SqlType) -> SqlError:
    if isinstance(raw, float):
        return SqlError(
            sql_errors.DATATYPE_MISMATCH,
            f"JSON number cannot be bound to {target.type_name}",
        )
    return SqlError(
        sql_errors.DATATYPE_MISMATCH,
        f"parameter of type {type(raw).__name__} cannot be bound to {target.type_name}",
    )


def infer_param_type(raw: Any) -> SqlType:
    """Choose a concrete output type for a context-free ``SELECT $1``."""

    if raw is None:
        return SqlType("TEXT", "text")
    if type(raw) is bool:
        return SqlType("BOOL", "boolean")
    if type(raw) is int:
        if -(2**31) <= raw <= 2**31 - 1:
            return SqlType("INT", "integer", int_bits=32)
        return SqlType("INT", "bigint", int_bits=64)
    if type(raw) is str:
        return SqlType("TEXT", "text")
    if type(raw) is float:
        # No binary floating type exists in v1; let binding report 42804.
        raise SqlError(
            sql_errors.DATATYPE_MISMATCH,
            "JSON floating-point parameters are not supported; pass DECIMAL as a string",
        )
    raise SqlError(
        sql_errors.DATATYPE_MISMATCH,
        "could not determine a SQL type for parameter",
    )


def cast_value(value: Any, source: SqlType, target: SqlType) -> Any:
    """Explicit SQL cast (``CAST(x AS type)`` / ``x::type``)."""

    if value is None:
        return None
    if source.code == target.code:
        # Same family: enforce the target width/precision/length.
        if source.code == "TIMESTAMP":
            return apply_type_constraints(value, target)
        return apply_type_constraints(value, target)
    if target.code == "TEXT":
        return apply_type_constraints(format_value_text(value, source), target)
    if source.code == "TEXT":
        return input_string(value, target)
    if source.code in ("INT", "DECIMAL") and target.code in ("INT", "DECIMAL"):
        if source.code == "INT" and target.code == "DECIMAL":
            return apply_type_constraints(Decimal(value), target)
        if source.code == "DECIMAL" and target.code == "INT":
            if not value.is_finite():
                raise _bad_input(target.type_name, value)
            rounded = value.to_integral_value(rounding=ROUND_HALF_UP)
            return apply_type_constraints(int(rounded), target)
        return apply_type_constraints(value, target)
    if source.code == "BOOL" and target.code == "INT":
        return apply_type_constraints(1 if value else 0, target)
    if source.code == "INT" and target.code == "BOOL":
        return value != 0
    if source.code == "DATE" and target.code == "TIMESTAMP":
        local_zone = datetime.now().astimezone().tzinfo or timezone.utc
        combined = datetime(
            value.year, value.month, value.day, tzinfo=local_zone
        )
        return apply_type_constraints(combined, target)
    if source.code == "DATE" and target.code == "TIMESTAMP_NTZ":
        return datetime(value.year, value.month, value.day)
    if source.code == "TIMESTAMP" and target.code == "DATE":
        return value.astimezone().date()
    if source.code == "TIMESTAMP_NTZ" and target.code == "DATE":
        return value.date()
    if source.code == "TIMESTAMP" and target.code == "TIMESTAMP_NTZ":
        local = value.astimezone()
        return local.replace(tzinfo=None)
    if source.code == "TIMESTAMP_NTZ" and target.code == "TIMESTAMP":
        local = value.astimezone()
        return apply_type_constraints(local, target)
    raise SqlError(
        CANNOT_CAST,
        f"cannot cast type {source.type_name} to {target.type_name}",
    )
