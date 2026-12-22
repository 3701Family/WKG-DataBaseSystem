"""Generic row-level constraint helpers shared by DDL and DML execution."""

from __future__ import annotations

from db_service.catalog.models import Catalog, ForeignKeyDef, TableDef
from db_service.common.errors import SqlError
from db_service.sql import sql_errors
from db_service.sql.coercion import apply_type_constraints
from db_service.sql.type_system import sql_type_from_column


def normalize_and_check_row(table: TableDef, row: tuple) -> tuple:
    """Enforce arity, SQL types, lengths/precision and NOT NULL."""

    if len(row) != len(table.columns):
        raise SqlError(
            sql_errors.DATATYPE_MISMATCH,
            f"table {table.name!r} expects {len(table.columns)} columns, got {len(row)}",
        )
    normalized: list = []
    for column, value in zip(table.columns, row):
        if value is None:
            if not column.nullable:
                raise SqlError(
                    sql_errors.NOT_NULL_VIOLATION,
                    f'null value in column "{column.name}" of relation "{table.name}" '
                    "violates not-null constraint",
                )
            normalized.append(None)
            continue
        if column.type_code == "INT" and type(value) is bool:
            raise SqlError(
                sql_errors.DATATYPE_MISMATCH,
                f'column "{column.name}" is of type {column.type_name} '
                f"but expression is of type boolean",
            )
        try:
            normalized.append(
                apply_type_constraints(value, sql_type_from_column(column))
            )
        except SqlError as exc:
            if exc.sqlstate == sql_errors.DATATYPE_MISMATCH:
                raise SqlError(
                    sql_errors.DATATYPE_MISMATCH,
                    f'column "{column.name}" is of type {column.type_name} '
                    f"but expression is not compatible",
                ) from None
            raise
    return tuple(normalized)


def unique_key_matches(table: TableDef, columns: list[str]) -> bool:
    columns = list(columns)
    if table.primary_key == columns:
        return True
    return any(list(unique.columns) == columns for unique in table.uniques)


def has_unique_key(
    catalog: Catalog, table: TableDef, columns: list[str], *, include_indexes: bool = True
) -> bool:
    if unique_key_matches(table, columns):
        return True
    if not include_indexes:
        return False
    return any(
        index.table_id == table.table_id
        and index.unique
        and index.columns == list(columns)
        for index in catalog.indexes.values()
    )


def referencing_foreign_keys(
    catalog: Catalog, referenced_table: str
) -> list[tuple[TableDef, ForeignKeyDef]]:
    found: list[tuple[TableDef, ForeignKeyDef]] = []
    for table in catalog.tables.values():
        for fk in table.foreign_keys:
            if fk.ref_table == referenced_table:
                found.append((table, fk))
    return found
