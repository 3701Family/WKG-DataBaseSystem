"""Logical data-dictionary models.

These models contain names, types, constraints, indexes and views.  The C++
extension never sees any of these names; it only receives integer IDs and
typed rows/keys.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

VALID_TYPE_CODES = (
    "BOOL",
    "INT",
    "DECIMAL",
    "TEXT",
    "DATE",
    "TIMESTAMP",
    "TIMESTAMP_NTZ",
    "BYTES",
)


@dataclass
class ColumnDef:
    name: str
    type_code: str
    type_name: str
    nullable: bool = True
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    int_bits: int | None = None
    default_sql: str | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "type_code": self.type_code,
            "type_name": self.type_name,
            "nullable": self.nullable,
            "length": self.length,
            "precision": self.precision,
            "scale": self.scale,
            "int_bits": self.int_bits,
            "default_sql": self.default_sql,
        }


@dataclass
class UniqueDef:
    name: str
    columns: list[str]

    def to_dict(self) -> dict:
        return {"name": self.name, "columns": list(self.columns)}


@dataclass
class ForeignKeyDef:
    name: str
    columns: list[str]
    ref_table: str
    ref_columns: list[str]
    on_delete: str = "NO ACTION"
    on_update: str = "NO ACTION"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "columns": list(self.columns),
            "ref_table": self.ref_table,
            "ref_columns": list(self.ref_columns),
            "on_delete": self.on_delete,
            "on_update": self.on_update,
        }


@dataclass
class CheckDef:
    name: str
    expression_sql: str

    def to_dict(self) -> dict:
        return {"name": self.name, "expression_sql": self.expression_sql}


@dataclass
class TableDef:
    table_id: int
    name: str
    columns: list[ColumnDef]
    primary_key: list[str] = field(default_factory=list)
    uniques: list[UniqueDef] = field(default_factory=list)
    foreign_keys: list[ForeignKeyDef] = field(default_factory=list)
    checks: list[CheckDef] = field(default_factory=list)
    owner: str = "wkg_admin"

    def to_dict(self) -> dict:
        return {
            "table_id": self.table_id,
            "name": self.name,
            "columns": [column.to_dict() for column in self.columns],
            "primary_key": list(self.primary_key),
            "uniques": [item.to_dict() for item in self.uniques],
            "foreign_keys": [item.to_dict() for item in self.foreign_keys],
            "checks": [item.to_dict() for item in self.checks],
            "owner": self.owner,
        }

    @property
    def column_types(self) -> tuple[str, ...]:
        return tuple(column.type_code for column in self.columns)

    def column(self, name: str) -> ColumnDef | None:
        for column in self.columns:
            if column.name == name:
                return column
        return None

    def column_index(self, name: str) -> int:
        for index, column in enumerate(self.columns):
            if column.name == name:
                return index
        raise KeyError(name)

    def key_types(self, column_names: list[str]) -> tuple[str, ...]:
        return tuple(self.columns[self.column_index(name)].type_code for name in column_names)

    def is_unique_key(self, column_names: list[str]) -> bool:
        columns = list(column_names)
        if self.primary_key == columns:
            return True
        return any(list(unique.columns) == columns for unique in self.uniques)


@dataclass
class IndexDef:
    index_id: int
    name: str
    table_id: int
    columns: list[str]
    unique: bool = False
    # None for a user index, otherwise "primary_key" or "unique".
    constraint: str | None = None
    constraint_name: str | None = None

    def to_dict(self) -> dict:
        return {
            "index_id": self.index_id,
            "name": self.name,
            "table_id": self.table_id,
            "columns": list(self.columns),
            "unique": self.unique,
            "constraint": self.constraint,
            "constraint_name": self.constraint_name,
        }

    @property
    def is_constraint_owned(self) -> bool:
        return self.constraint is not None


@dataclass
class ViewDef:
    name: str
    definition_sql: str
    owner: str = "wkg_admin"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "definition_sql": self.definition_sql,
            "owner": self.owner,
        }


@dataclass
class SchemaDef:
    name: str
    owner: str = "wkg_admin"

    def to_dict(self) -> dict:
        return {"name": self.name, "owner": self.owner}


@dataclass
class RoleDef:
    name: str
    can_login: bool = False
    password_hash: str | None = None
    disabled: bool = False
    superuser: bool = False
    memberships: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "can_login": self.can_login,
            "password_hash": self.password_hash,
            "disabled": self.disabled,
            "superuser": self.superuser,
            "memberships": list(self.memberships),
        }


@dataclass
class GrantDef:
    grantee: str
    privilege: str
    object_type: str
    object_name: str
    grant_option: bool = False
    grantor: str | None = None
    columns: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "grantee": self.grantee,
            "privilege": self.privilege,
            "object_type": self.object_type,
            "object_name": self.object_name,
            "grant_option": self.grant_option,
            "grantor": self.grantor,
            "columns": list(self.columns),
        }


@dataclass
class SequenceDef:
    name: str
    start_value: int = 1
    increment: int = 1
    min_value: int = 1
    max_value: int = 2**63 - 1
    cycle: bool = False
    next_value: int = 1
    owner: str = "wkg_admin"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "start_value": self.start_value,
            "increment": self.increment,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "cycle": self.cycle,
            "next_value": self.next_value,
            "owner": self.owner,
        }


@dataclass
class FunctionDef:
    name: str
    args: list[tuple[str, str, str | None]]  # (arg name, type SQL text, default SQL or None)
    return_type: str
    language: str
    body: str
    volatility: str = "VOLATILE"
    security: str = "INVOKER"
    owner: str = "wkg_admin"

    @property
    def signature(self) -> str:
        return f"{self.name}({','.join(arg[1] for arg in self.args)})"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "args": [list(arg) for arg in self.args],
            "return_type": self.return_type,
            "language": self.language,
            "body": self.body,
            "volatility": self.volatility,
            "security": self.security,
            "owner": self.owner,
        }


@dataclass
class TriggerDef:
    name: str
    table_name: str
    timing: str  # BEFORE / AFTER
    events: list[str]  # INSERT / UPDATE / DELETE
    orientation: str  # ROW / STATEMENT
    function_name: str
    owner: str = "wkg_admin"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "table_name": self.table_name,
            "timing": self.timing,
            "events": list(self.events),
            "orientation": self.orientation,
            "function_name": self.function_name,
            "owner": self.owner,
        }


@dataclass
class Catalog:
    """In-memory snapshot of the authoritative dictionary rows in the Engine."""

    tables: dict[str, TableDef] = field(default_factory=dict)
    indexes: dict[str, IndexDef] = field(default_factory=dict)
    views: dict[str, ViewDef] = field(default_factory=dict)
    schemas: dict[str, SchemaDef] = field(
        default_factory=lambda: {"public": SchemaDef("public")}
    )
    roles: dict[str, RoleDef] = field(
        default_factory=lambda: {"wkg_admin": RoleDef("wkg_admin", superuser=True)}
    )
    grants: list[GrantDef] = field(default_factory=list)
    sequences: dict[str, SequenceDef] = field(default_factory=dict)
    functions: dict[str, FunctionDef] = field(default_factory=dict)
    function_overloads: list[FunctionDef] = field(default_factory=list)
    triggers: dict[str, TriggerDef] = field(default_factory=dict)
    next_table_id: int = 2
    next_index_id: int = 1
    version: int = 2
    dict_rid: int | None = None

    def table_by_id(self, table_id: int) -> TableDef | None:
        for table in self.tables.values():
            if table.table_id == table_id:
                return table
        return None

    def index_by_id(self, index_id: int) -> IndexDef | None:
        for index in self.indexes.values():
            if index.index_id == index_id:
                return index
        return None

    def indexes_for_table(self, table_id: int) -> list[IndexDef]:
        return [index for index in self.indexes.values() if index.table_id == table_id]

    def relation_kind(self, name: str) -> str | None:
        if name in self.tables:
            return "table"
        if name in self.views:
            return "view"
        return None

    def resolve_relation(
        self, name: str, search_path: tuple[str, ...] | list[str] = ("public",)
    ) -> str | None:
        if "." in name:
            return name if self.relation_kind(name) is not None else None
        for schema in search_path:
            candidate = name if schema == "public" else f"{schema}.{name}"
            if self.relation_kind(candidate) is not None:
                return candidate
        return None

    def resolve_sequence(
        self, name: str, search_path: tuple[str, ...] | list[str] = ("public",)
    ) -> str | None:
        if "." in name:
            return name if name in self.sequences else None
        for schema in search_path:
            candidate = name if schema == "public" else f"{schema}.{name}"
            if candidate in self.sequences:
                return candidate
        return None

    def qualify_new(self, name: str, search_path: tuple[str, ...] | list[str]) -> str:
        if "." in name:
            return name
        schemas = [item for item in search_path if item in self.schemas]
        schema = schemas[0] if schemas else "public"
        return name if schema == "public" else f"{schema}.{name}"

    def schema_of(self, name: str) -> str:
        return name.split(".", 1)[0] if "." in name else "public"

    def local_name(self, name: str) -> str:
        return name.split(".", 1)[1] if "." in name else name

    def table_names(self) -> list[str]:
        return list(self.tables)

    def allocate_table_id(self) -> int:
        table_id = self.next_table_id
        self.next_table_id += 1
        return table_id

    def allocate_index_id(self) -> int:
        index_id = self.next_index_id
        self.next_index_id += 1
        return index_id

    def clone(self) -> "Catalog":
        return copy.deepcopy(self)

    def replace(self, other: "Catalog") -> None:
        self.tables = other.tables
        self.indexes = other.indexes
        self.views = other.views
        self.schemas = other.schemas
        self.roles = other.roles
        self.grants = other.grants
        self.sequences = other.sequences
        self.functions = other.functions
        self.function_overloads = other.function_overloads
        self.triggers = other.triggers
        self.next_table_id = other.next_table_id
        self.next_index_id = other.next_index_id
        self.version = other.version
        self.dict_rid = other.dict_rid

    def to_dict(self) -> dict[str, Any]:
        # Kept here to make round-tripping easy; validation lives in dictionary.
        return {
            "version": self.version,
            "next_table_id": self.next_table_id,
            "next_index_id": self.next_index_id,
            "tables": [
                self.tables[name].to_dict()
                for name in sorted(self.tables)
            ],
            "indexes": [
                self.indexes[name].to_dict()
                for name in sorted(self.indexes)
            ],
            "views": [
                self.views[name].to_dict()
                for name in sorted(self.views)
            ],
            "schemas": [self.schemas[name].to_dict() for name in sorted(self.schemas)],
            "roles": [self.roles[name].to_dict() for name in sorted(self.roles)],
            "grants": [item.to_dict() for item in self.grants],
            "sequences": [
                self.sequences[name].to_dict() for name in sorted(self.sequences)
            ],
            "functions": [
                self.functions[name].to_dict() for name in sorted(self.functions)
            ],
            "function_overloads": [
                item.to_dict() for item in self.function_overloads
            ],
            "triggers": [
                self.triggers[name].to_dict() for name in sorted(self.triggers)
            ],
        }
