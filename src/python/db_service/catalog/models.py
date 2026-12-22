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

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "columns": list(self.columns),
            "ref_table": self.ref_table,
            "ref_columns": list(self.ref_columns),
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

    def to_dict(self) -> dict:
        return {
            "table_id": self.table_id,
            "name": self.name,
            "columns": [column.to_dict() for column in self.columns],
            "primary_key": list(self.primary_key),
            "uniques": [item.to_dict() for item in self.uniques],
            "foreign_keys": [item.to_dict() for item in self.foreign_keys],
            "checks": [item.to_dict() for item in self.checks],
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

    def to_dict(self) -> dict:
        return {"name": self.name, "definition_sql": self.definition_sql}


@dataclass
class Catalog:
    """In-memory snapshot of the authoritative dictionary rows in the Engine."""

    tables: dict[str, TableDef] = field(default_factory=dict)
    indexes: dict[str, IndexDef] = field(default_factory=dict)
    views: dict[str, ViewDef] = field(default_factory=dict)
    next_table_id: int = 2
    next_index_id: int = 1
    version: int = 1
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
        }
