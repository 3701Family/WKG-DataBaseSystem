"""Logical SQL types and their mapping to the eight storage type codes."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from db_service.common.errors import SqlError
from db_service.sql import sql_errors

if TYPE_CHECKING:  # pragma: no cover
    from db_service.catalog.models import ColumnDef

INT_WIDTH_NAMES = {16: "smallint", 32: "integer", 64: "bigint"}


@dataclass(frozen=True)
class SqlType:
    code: str
    type_name: str
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    int_bits: int | None = None

    @property
    def type_code(self) -> str:
        return self.code

    @property
    def is_numeric(self) -> bool:
        return self.code in ("INT", "DECIMAL")


@dataclass(frozen=True)
class TypeSpec:
    """Parsed type name before resolving aliases and modifiers."""

    name: str
    modifiers: tuple[int, ...] = ()
    with_time_zone: bool | None = None


BOOL_TYPE = SqlType("BOOL", "boolean")
DATE_TYPE = SqlType("DATE", "date")
TIMESTAMP_TYPE = SqlType("TIMESTAMP", "timestamp with time zone")
TIMESTAMP_NTZ_TYPE = SqlType("TIMESTAMP_NTZ", "timestamp without time zone")
BYTES_TYPE = SqlType("BYTES", "bytea")


def int_type(bits: int = 32) -> SqlType:
    return SqlType("INT", INT_WIDTH_NAMES[bits], int_bits=bits)


def decimal_type(precision: int | None = None, scale: int | None = None) -> SqlType:
    if precision is None:
        return SqlType("DECIMAL", "numeric")
    display = (
        f"numeric({precision},{scale})"
        if scale
        else f"numeric({precision})"
    )
    return SqlType(
        "DECIMAL", display, precision=precision, scale=scale if scale is not None else 0
    )


def text_type(length: int | None = None) -> SqlType:
    if length is None:
        return SqlType("TEXT", "text")
    return SqlType("TEXT", f"character varying({length})", length=length)


def sql_type_from_column(column: "ColumnDef") -> SqlType:
    return SqlType(
        code=column.type_code,
        type_name=column.type_name,
        length=column.length,
        precision=column.precision,
        scale=column.scale,
        int_bits=column.int_bits,
    )


def int_bounds(bits: int) -> tuple[int, int]:
    if bits == 16:
        return -32768, 32767
    if bits == 32:
        return -(2**31), 2**31 - 1
    return -(2**63), 2**63 - 1


_UNSUPPORTED_TYPES = {
    "serial",
    "bigserial",
    "smallserial",
    "uuid",
    "json",
    "jsonb",
    "real",
    "float",
    "double precision",
    "money",
    "time",
    "timetz",
    "interval",
    "xml",
    "inet",
    "cidr",
    "macaddr",
    "char",
    "character",
    "bpchar",
    "bit",
    "varbit",
    "point",
    "box",
    "path",
    "polygon",
    "circle",
    "hstore",
}


def resolve_type_spec(spec: TypeSpec) -> SqlType:
    name = spec.name.lower()
    mods = spec.modifiers

    def no_modifiers() -> None:
        if mods:
            raise SqlError(
                sql_errors.SYNTAX_ERROR,
                f"type modifier is not allowed for type {name}",
            )

    if name in ("boolean", "bool"):
        no_modifiers()
        return BOOL_TYPE
    if name in ("smallint", "int2"):
        no_modifiers()
        return int_type(16)
    if name in ("integer", "int", "int4"):
        no_modifiers()
        return int_type(32)
    if name in ("bigint", "int8"):
        no_modifiers()
        return int_type(64)
    if name in ("numeric", "decimal"):
        if not mods:
            return decimal_type()
        if len(mods) > 2 or any(
            isinstance(value, bool) or not isinstance(value, int) for value in mods
        ):
            raise SqlError(
                sql_errors.INVALID_PARAMETER_VALUE,
                f"invalid type modifier for {name}",
            )
        precision = mods[0]
        scale = mods[1] if len(mods) == 2 else 0
        if not 1 <= precision <= 38 or not 0 <= scale <= precision:
            raise SqlError(
                sql_errors.INVALID_PARAMETER_VALUE,
                f"NUMERIC precision must be 1..38 and scale 0..precision",
            )
        return decimal_type(precision, scale)
    if name == "text":
        no_modifiers()
        return text_type()
    if name in ("varchar", "character varying"):
        if not mods:
            return text_type()
        if len(mods) != 1 or mods[0] <= 0:
            raise SqlError(
                sql_errors.INVALID_PARAMETER_VALUE,
                "length for type varchar must be at least 1",
            )
        return text_type(mods[0])
    if name == "date":
        no_modifiers()
        return DATE_TYPE
    if name in ("timestamp", "timestamptz"):
        if len(mods) > 1 or (mods and not 0 <= mods[0] <= 6):
            raise SqlError(
                sql_errors.INVALID_PARAMETER_VALUE,
                "invalid precision for timestamp",
            )
        with_tz = spec.with_time_zone
        if with_tz is None:
            with_tz = name == "timestamptz"
        return TIMESTAMP_TYPE if with_tz else TIMESTAMP_NTZ_TYPE
    if name == "bytea":
        no_modifiers()
        return BYTES_TYPE
    if name in _UNSUPPORTED_TYPES:
        raise SqlError(
            sql_errors.FEATURE_NOT_SUPPORTED,
            f"type {name} is not supported in v1",
        )
    raise SqlError(sql_errors.UNDEFINED_TYPE, f'type "{name}" does not exist')


def decimal_from_text(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise SqlError(
            sql_errors.INVALID_TEXT_REPRESENTATION,
            f'invalid input syntax for type numeric: "{text}"',
        ) from exc
    if not value.is_finite():
        raise SqlError(
            sql_errors.INVALID_TEXT_REPRESENTATION,
            f'invalid input syntax for type numeric: "{text}"',
        )
    return value
