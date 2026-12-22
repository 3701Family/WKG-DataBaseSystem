"""Persistent catalog encoding and validation.

The authoritative dictionary is one ordinary row in reserved ``table_id=1``.
Its payload is UTF-8 JSON; the Engine treats it like any other text row, so
dictionary changes commit or roll back together with physical DDL.
"""

from __future__ import annotations

import json
from typing import Any

from db_service.catalog.models import (
    VALID_TYPE_CODES,
    Catalog,
    CheckDef,
    ColumnDef,
    ForeignKeyDef,
    IndexDef,
    TableDef,
    UniqueDef,
    ViewDef,
)
from db_service.common.errors import ConsistencyError
from db_service.storage.engine_gateway import EngineGateway

DICTIONARY_TABLE_ID = 1
DICTIONARY_COLUMN_TYPES = ("TEXT", "TEXT")
DICTIONARY_ROOT_KEY = "root"
DICTIONARY_VERSION = 1


def serialize_catalog(catalog: Catalog) -> str:
    return json.dumps(
        catalog.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def _bad(message: str) -> ConsistencyError:
    return ConsistencyError(message)


def _as_dict(value: Any, what: str) -> dict:
    if not isinstance(value, dict):
        raise _bad(f"{what} must be an object")
    return value


def _as_list(value: Any, what: str) -> list:
    if not isinstance(value, list):
        raise _bad(f"{what} must be a list")
    return value


def _as_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or value == "":
        raise _bad(f"{what} must be a non-empty string")
    return value


def _as_bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise _bad(f"{what} must be a boolean")
    return value


def _as_int(value: Any, what: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(f"{what} must be an integer")
    if minimum is not None and value < minimum:
        raise _bad(f"{what} must be at least {minimum}")
    return value


def _optional_int(value: Any, what: str) -> int | None:
    if value is None:
        return None
    return _as_int(value, what)


def _optional_str(value: Any, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _bad(f"{what} must be a string or null")
    return value


def _column_from_dict(data: Any, table_name: str, index: int) -> ColumnDef:
    what = f"table {table_name!r} column[{index}]"
    obj = _as_dict(data, what)
    name = _as_str(obj.get("name"), f"{what}.name")
    type_code = obj.get("type_code")
    if type_code not in VALID_TYPE_CODES:
        raise _bad(f"{what}.type_code is not a supported type code")
    type_name = _as_str(obj.get("type_name"), f"{what}.type_name")
    nullable = _as_bool(obj.get("nullable"), f"{what}.nullable")
    length = _optional_int(obj.get("length"), f"{what}.length")
    precision = _optional_int(obj.get("precision"), f"{what}.precision")
    scale = _optional_int(obj.get("scale"), f"{what}.scale")
    int_bits = _optional_int(obj.get("int_bits"), f"{what}.int_bits")
    default_sql = _optional_str(obj.get("default_sql"), f"{what}.default_sql")
    if length is not None and length <= 0:
        raise _bad(f"{what}.length must be positive")
    if type_code == "INT":
        if int_bits not in (16, 32, 64):
            raise _bad(f"{what}.int_bits must be 16, 32 or 64")
    elif int_bits is not None:
        raise _bad(f"{what}.int_bits is only valid for INT")
    if type_code == "DECIMAL":
        if (precision is None) != (scale is None):
            raise _bad(f"{what} precision/scale must both be set or both be null")
        if precision is not None:
            if not 1 <= precision <= 38 or not 0 <= scale <= precision:
                raise _bad(f"{what} has invalid decimal precision/scale")
    elif precision is not None or scale is not None:
        raise _bad(f"{what} precision/scale are only valid for DECIMAL")
    if type_code != "TEXT" and length is not None:
        raise _bad(f"{what}.length is only valid for TEXT/VARCHAR")
    return ColumnDef(
        name=name,
        type_code=type_code,
        type_name=type_name,
        nullable=nullable,
        length=length,
        precision=precision,
        scale=scale,
        int_bits=int_bits,
        default_sql=default_sql,
    )


def _table_from_dict(data: Any) -> TableDef:
    obj = _as_dict(data, "table")
    name = _as_str(obj.get("name"), "table.name")
    table_id = _as_int(obj.get("table_id"), f"table {name!r}.table_id", 2)
    raw_columns = _as_list(obj.get("columns"), f"table {name!r}.columns")
    if not raw_columns:
        raise _bad(f"table {name!r} has no columns")
    columns = [
        _column_from_dict(item, name, idx)
        for idx, item in enumerate(raw_columns)
    ]
    column_names = [column.name for column in columns]
    if len(set(column_names)) != len(column_names):
        raise _bad(f"table {name!r} has duplicate column names")

    primary_key = _as_list(obj.get("primary_key"), f"table {name!r}.primary_key")
    if not all(isinstance(item, str) and item for item in primary_key):
        raise _bad(f"table {name!r}.primary_key contains an invalid column")
    if len(set(primary_key)) != len(primary_key):
        raise _bad(f"table {name!r}.primary_key contains duplicates")
    for column_name in primary_key:
        if column_name not in column_names:
            raise _bad(f"table {name!r}.primary_key references an unknown column")
        if next(c for c in columns if c.name == column_name).nullable:
            raise _bad(f"table {name!r}.primary_key column must be NOT NULL")

    unique_defs: list[UniqueDef] = []
    for idx, item in enumerate(_as_list(obj.get("uniques"), f"table {name!r}.uniques")):
        uobj = _as_dict(item, f"table {name!r}.uniques[{idx}]")
        unique_name = _as_str(uobj.get("name"), f"table {name!r}.uniques[{idx}].name")
        cols = _as_list(uobj.get("columns"), f"table {name!r}.uniques[{idx}].columns")
        if not cols or not all(isinstance(c, str) and c in column_names for c in cols):
            raise _bad(f"table {name!r} has an invalid unique column list")
        if len(set(cols)) != len(cols):
            raise _bad(f"table {name!r}.uniques[{idx}] contains duplicate columns")
        unique_defs.append(UniqueDef(name=unique_name, columns=list(cols)))

    foreign_keys: list[ForeignKeyDef] = []
    for idx, item in enumerate(
        _as_list(obj.get("foreign_keys"), f"table {name!r}.foreign_keys")
    ):
        fobj = _as_dict(item, f"table {name!r}.foreign_keys[{idx}]")
        fk_name = _as_str(fobj.get("name"), f"table {name!r}.foreign_keys[{idx}].name")
        cols = _as_list(fobj.get("columns"), f"table {name!r}.foreign_keys[{idx}].columns")
        ref_cols = _as_list(
            fobj.get("ref_columns"), f"table {name!r}.foreign_keys[{idx}].ref_columns"
        )
        ref_table = _as_str(
            fobj.get("ref_table"), f"table {name!r}.foreign_keys[{idx}].ref_table"
        )
        if not cols or not all(isinstance(c, str) and c in column_names for c in cols):
            raise _bad(f"table {name!r} has an invalid foreign-key column list")
        if len(set(cols)) != len(cols):
            raise _bad(f"table {name!r}.foreign_keys[{idx}] contains duplicate columns")
        if not ref_cols or not all(isinstance(c, str) and c for c in ref_cols):
            raise _bad(f"table {name!r} has an invalid referenced column list")
        if len(cols) != len(ref_cols):
            raise _bad(f"table {name!r}.foreign_keys[{idx}] has mismatched column counts")
        foreign_keys.append(
            ForeignKeyDef(
                name=fk_name,
                columns=list(cols),
                ref_table=ref_table,
                ref_columns=list(ref_cols),
            )
        )

    checks: list[CheckDef] = []
    for idx, item in enumerate(_as_list(obj.get("checks"), f"table {name!r}.checks")):
        cobj = _as_dict(item, f"table {name!r}.checks[{idx}]")
        checks.append(
            CheckDef(
                name=_as_str(cobj.get("name"), f"table {name!r}.checks[{idx}].name"),
                expression_sql=_as_str(
                    cobj.get("expression_sql"),
                    f"table {name!r}.checks[{idx}].expression_sql",
                ),
            )
        )
    return TableDef(
        table_id=table_id,
        name=name,
        columns=columns,
        primary_key=list(primary_key),
        uniques=unique_defs,
        foreign_keys=foreign_keys,
        checks=checks,
    )


def _index_from_dict(data: Any) -> IndexDef:
    obj = _as_dict(data, "index")
    name = _as_str(obj.get("name"), "index.name")
    index_id = _as_int(obj.get("index_id"), f"index {name!r}.index_id", 1)
    table_id = _as_int(obj.get("table_id"), f"index {name!r}.table_id", 1)
    columns = _as_list(obj.get("columns"), f"index {name!r}.columns")
    if not columns or not all(isinstance(item, str) and item for item in columns):
        raise _bad(f"index {name!r} has an invalid column list")
    if len(set(columns)) != len(columns):
        raise _bad(f"index {name!r} contains duplicate columns")
    unique = _as_bool(obj.get("unique"), f"index {name!r}.unique")
    constraint = obj.get("constraint")
    if constraint not in (None, "primary_key", "unique"):
        raise _bad(f"index {name!r}.constraint is invalid")
    constraint_name = _optional_str(
        obj.get("constraint_name"), f"index {name!r}.constraint_name"
    )
    if constraint is None and constraint_name is not None:
        raise _bad(f"index {name!r} has a constraint_name without a constraint")
    if constraint is not None and constraint_name is None:
        raise _bad(f"index {name!r} is missing its constraint_name")
    return IndexDef(
        index_id=index_id,
        name=name,
        table_id=table_id,
        columns=list(columns),
        unique=unique,
        constraint=constraint,
        constraint_name=constraint_name,
    )


def catalog_from_dict(data: Any) -> Catalog:
    """Parse and fully validate a dictionary payload."""

    obj = _as_dict(data, "catalog")
    version = obj.get("version")
    if isinstance(version, bool) or version != DICTIONARY_VERSION:
        raise _bad(
            f"unsupported or missing dictionary version {version!r}; "
            f"expected {DICTIONARY_VERSION}"
        )
    next_table_id = _as_int(obj.get("next_table_id"), "catalog.next_table_id", 2)
    next_index_id = _as_int(obj.get("next_index_id"), "catalog.next_index_id", 1)

    catalog = Catalog(version=version, next_table_id=next_table_id, next_index_id=next_index_id)
    seen_table_ids: set[int] = set()
    for idx, raw_table in enumerate(_as_list(obj.get("tables"), "catalog.tables")):
        table = _table_from_dict(raw_table)
        if table.table_id in seen_table_ids or table.table_id == DICTIONARY_TABLE_ID:
            raise _bad(f"duplicate or reserved table_id {table.table_id}")
        seen_table_ids.add(table.table_id)
        if table.name in catalog.tables:
            raise _bad(f"duplicate table name {table.name!r}")
        catalog.tables[table.name] = table

    seen_index_ids: set[int] = set()
    for raw_index in _as_list(obj.get("indexes"), "catalog.indexes"):
        index = _index_from_dict(raw_index)
        if index.index_id in seen_index_ids:
            raise _bad(f"duplicate index_id {index.index_id}")
        seen_index_ids.add(index.index_id)
        if index.name in catalog.indexes:
            raise _bad(f"duplicate index name {index.name!r}")
        table = catalog.table_by_id(index.table_id)
        if table is None:
            raise _bad(f"index {index.name!r} references unknown table_id {index.table_id}")
        column_names = {column.name for column in table.columns}
        if not all(column in column_names for column in index.columns):
            raise _bad(f"index {index.name!r} references an unknown column")
        catalog.indexes[index.name] = index

    for raw_view in _as_list(obj.get("views"), "catalog.views"):
        vobj = _as_dict(raw_view, "view")
        name = _as_str(vobj.get("name"), "view.name")
        definition = _as_str(vobj.get("definition_sql"), f"view {name!r}.definition_sql")
        if name in catalog.views or name in catalog.tables:
            raise _bad(f"view name {name!r} collides with another relation")
        catalog.views[name] = ViewDef(name=name, definition_sql=definition)

    _validate_semantics(catalog)
    return catalog


def _validate_semantics(catalog: Catalog) -> None:
    if catalog.next_table_id <= max([DICTIONARY_TABLE_ID, *[t.table_id for t in catalog.tables.values()]]):
        raise _bad("next_table_id is not larger than every allocated table_id")
    if catalog.next_index_id <= max([0, *[i.index_id for i in catalog.indexes.values()]]):
        raise _bad("next_index_id is not larger than every allocated index_id")

    for table in catalog.tables.values():
        column_map = {column.name: column for column in table.columns}
        table_indexes = catalog.indexes_for_table(table.table_id)

        pk_indexes = [i for i in table_indexes if i.constraint == "primary_key"]
        if table.primary_key:
            if len(pk_indexes) != 1:
                raise _bad(f"table {table.name!r} primary key index is inconsistent")
            pk_index = pk_indexes[0]
            if (
                not pk_index.unique
                or pk_index.columns != table.primary_key
                or pk_index.constraint_name != f"__pk_{table.name}"
            ):
                raise _bad(f"table {table.name!r} primary key index does not match")
        elif pk_indexes:
            raise _bad(f"table {table.name!r} has a primary key index without a primary key")

        for unique in table.uniques:
            matches = [
                i
                for i in table_indexes
                if i.constraint == "unique" and i.constraint_name == unique.name
            ]
            if len(matches) != 1:
                raise _bad(f"table {table.name!r} unique constraint {unique.name!r} is inconsistent")
            idx = matches[0]
            if not idx.unique or idx.columns != unique.columns:
                raise _bad(f"table {table.name!r} unique constraint index does not match")
        for idx_def in table_indexes:
            if idx_def.constraint == "unique" and not any(
                u.name == idx_def.constraint_name for u in table.uniques
            ):
                raise _bad(f"table {table.name!r} has an orphan unique index")

        for fk in table.foreign_keys:
            if len(fk.columns) != len(fk.ref_columns):
                raise _bad(f"table {table.name!r} foreign key {fk.name!r} has mismatched columns")
            if fk.ref_table not in catalog.tables:
                raise _bad(f"table {table.name!r} foreign key {fk.name!r} references missing table")
            ref = catalog.tables[fk.ref_table]
            ref_map = {column.name: column for column in ref.columns}
            if any(column not in ref_map for column in fk.ref_columns):
                raise _bad(f"table {table.name!r} foreign key {fk.name!r} references unknown column")
            for local_name, ref_name in zip(fk.columns, fk.ref_columns):
                if column_map[local_name].type_code != ref_map[ref_name].type_code:
                    raise _bad(f"table {table.name!r} foreign key {fk.name!r} has incompatible types")
            if not _has_unique_key(catalog, ref, fk.ref_columns):
                raise _bad(
                    f"table {table.name!r} foreign key {fk.name!r} does not reference a unique key"
                )


def _has_unique_key(catalog: Catalog, table: TableDef, columns: list[str]) -> bool:
    if table.primary_key == columns:
        return True
    if any(unique.columns == columns for unique in table.uniques):
        return True
    return any(
        index.table_id == table.table_id
        and index.unique
        and index.columns == columns
        for index in catalog.indexes.values()
    )


def write_catalog_row(gateway: EngineGateway, catalog: Catalog) -> None:
    """Update the reserved dictionary row inside the current Engine transaction."""

    if catalog.dict_rid is None:
        raise ConsistencyError("dictionary root row has not been located")
    payload = serialize_catalog(catalog)
    updated = gateway.table_update(
        DICTIONARY_TABLE_ID,
        DICTIONARY_COLUMN_TYPES,
        catalog.dict_rid,
        (DICTIONARY_ROOT_KEY, payload),
    )
    if not updated:
        raise ConsistencyError("dictionary root row disappeared during update")
