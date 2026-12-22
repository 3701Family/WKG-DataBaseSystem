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
    FunctionDef,
    GrantDef,
    IndexDef,
    RoleDef,
    SchemaDef,
    SequenceDef,
    TableDef,
    TriggerDef,
    UniqueDef,
    ViewDef,
)
from db_service.common.errors import ConsistencyError
from db_service.storage.engine_gateway import EngineGateway

DICTIONARY_TABLE_ID = 1
DICTIONARY_COLUMN_TYPES = ("TEXT", "TEXT")
DICTIONARY_ROOT_KEY = "root"
DICTIONARY_VERSION = 2
SUPPORTED_DICTIONARY_VERSIONS = (1, 2)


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
                on_delete=str(fobj.get("on_delete", "NO ACTION")),
                on_update=str(fobj.get("on_update", "NO ACTION")),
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
        owner=_optional_str(obj.get("owner"), f"table {name!r}.owner") or "wkg_admin",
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
    if isinstance(version, bool) or version not in SUPPORTED_DICTIONARY_VERSIONS:
        raise _bad(
            f"unsupported or missing dictionary version {version!r}; "
            f"expected one of {SUPPORTED_DICTIONARY_VERSIONS}"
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
        catalog.views[name] = ViewDef(
            name=name,
            definition_sql=definition,
            owner=_optional_str(vobj.get("owner"), f"view {name!r}.owner")
            or "wkg_admin",
        )

    if version >= 2:
        for raw in _as_list(obj.get("schemas", []), "catalog.schemas"):
            sobj = _as_dict(raw, "schema")
            name = _as_str(sobj.get("name"), "schema.name")
            catalog.schemas[name] = SchemaDef(
                name=name, owner=_optional_str(sobj.get("owner"), "schema.owner") or "wkg_admin"
            )
        for raw in _as_list(obj.get("roles", []), "catalog.roles"):
            robj = _as_dict(raw, "role")
            name = _as_str(robj.get("name"), "role.name")
            memberships = _as_list(robj.get("memberships", []), f"role {name!r}.memberships")
            if not all(isinstance(item, str) and item for item in memberships):
                raise _bad(f"role {name!r} has invalid memberships")
            catalog.roles[name] = RoleDef(
                name=name,
                can_login=_as_bool(robj.get("can_login", False), f"role {name!r}.can_login"),
                password_hash=_optional_str(robj.get("password_hash"), f"role {name!r}.password_hash"),
                disabled=_as_bool(robj.get("disabled", False), f"role {name!r}.disabled"),
                superuser=_as_bool(robj.get("superuser", False), f"role {name!r}.superuser"),
                memberships=list(memberships),
            )
        for raw in _as_list(obj.get("grants", []), "catalog.grants"):
            gobj = _as_dict(raw, "grant")
            catalog.grants.append(
                GrantDef(
                    grantee=_as_str(gobj.get("grantee"), "grant.grantee"),
                    privilege=_as_str(gobj.get("privilege"), "grant.privilege").upper(),
                    object_type=_as_str(gobj.get("object_type"), "grant.object_type").lower(),
                    object_name=_as_str(gobj.get("object_name"), "grant.object_name"),
                    grant_option=_as_bool(gobj.get("grant_option", False), "grant.grant_option"),
                    grantor=_optional_str(gobj.get("grantor"), "grant.grantor"),
                    columns=[str(item) for item in _as_list(gobj.get("columns", []), "grant.columns")],
                )
            )
        for raw in _as_list(obj.get("sequences", []), "catalog.sequences"):
            qobj = _as_dict(raw, "sequence")
            name = _as_str(qobj.get("name"), "sequence.name")
            catalog.sequences[name] = SequenceDef(
                name=name,
                start_value=_as_int(qobj.get("start_value"), "sequence.start_value"),
                increment=_as_int(qobj.get("increment"), "sequence.increment"),
                min_value=_as_int(qobj.get("min_value"), "sequence.min_value"),
                max_value=_as_int(qobj.get("max_value"), "sequence.max_value"),
                cycle=_as_bool(qobj.get("cycle", False), "sequence.cycle"),
                next_value=_as_int(qobj.get("next_value"), "sequence.next_value"),
                owner=_optional_str(qobj.get("owner"), "sequence.owner") or "wkg_admin",
            )
        for raw in _as_list(obj.get("functions", []), "catalog.functions"):
            fobj = _as_dict(raw, "function")
            name = _as_str(fobj.get("name"), "function.name")
            args = []
            for arg in _as_list(fobj.get("args", []), "function.args"):
                if not isinstance(arg, list) or len(arg) != 3:
                    raise _bad("function args must be [name, type, default]")
                args.append((str(arg[0]), str(arg[1]), None if arg[2] is None else str(arg[2])))
            catalog.functions[name] = FunctionDef(
                name=name,
                args=args,
                return_type=_as_str(fobj.get("return_type"), "function.return_type"),
                language=_as_str(fobj.get("language"), "function.language"),
                body=_as_str(fobj.get("body"), "function.body"),
                volatility=str(fobj.get("volatility", "VOLATILE")),
                security=str(fobj.get("security", "INVOKER")),
                owner=_optional_str(fobj.get("owner"), "function.owner") or "wkg_admin",
            )
        for raw in _as_list(obj.get("function_overloads", []), "catalog.function_overloads"):
            fobj = _as_dict(raw, "function_overload")
            name = _as_str(fobj.get("name"), "function.name")
            args = []
            for arg in _as_list(fobj.get("args", []), "function.args"):
                if not isinstance(arg, list) or len(arg) != 3:
                    raise _bad("function args must be [name, type, default]")
                args.append((str(arg[0]), str(arg[1]), None if arg[2] is None else str(arg[2])))
            catalog.function_overloads.append(FunctionDef(
                name=name,
                args=args,
                return_type=_as_str(fobj.get("return_type"), "function.return_type"),
                language=_as_str(fobj.get("language"), "function.language"),
                body=_as_str(fobj.get("body"), "function.body"),
                volatility=str(fobj.get("volatility", "VOLATILE")),
                security=str(fobj.get("security", "INVOKER")),
                owner=_optional_str(fobj.get("owner"), "function.owner") or "wkg_admin",
            ))
        for raw in _as_list(obj.get("triggers", []), "catalog.triggers"):
            tobj = _as_dict(raw, "trigger")
            name = _as_str(tobj.get("name"), "trigger.name")
            events = _as_list(tobj.get("events", []), "trigger.events")
            catalog.triggers[name] = TriggerDef(
                name=name,
                table_name=_as_str(tobj.get("table_name"), "trigger.table_name"),
                timing=str(tobj.get("timing", "BEFORE")),
                events=[str(item) for item in events],
                orientation=str(tobj.get("orientation", "ROW")),
                function_name=_as_str(tobj.get("function_name"), "trigger.function_name"),
                owner=_optional_str(tobj.get("owner"), "trigger.owner") or "wkg_admin",
            )

    # Version 1 catalogs migrate in memory to version 2; startup persists it.
    if version == 1:
        catalog.version = 2
    _ensure_v2_defaults(catalog)

    _validate_semantics(catalog)
    return catalog


def _ensure_v2_defaults(catalog: Catalog) -> None:
    if "public" not in catalog.schemas:
        catalog.schemas["public"] = SchemaDef("public")
    if "wkg_admin" not in catalog.roles:
        catalog.roles["wkg_admin"] = RoleDef("wkg_admin", superuser=True)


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
