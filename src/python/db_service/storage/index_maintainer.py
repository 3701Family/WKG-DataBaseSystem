"""Explicit Python-side maintenance of every B+ tree index."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from db_service.catalog.models import IndexDef, TableDef
from db_service.common.errors import SqlError
from db_service.sql import sql_errors
from db_service.storage.engine_gateway import EngineGateway


class IndexMaintainer:
    def __init__(self, gateway: EngineGateway) -> None:
        self.gateway = gateway

    @staticmethod
    def key_types(table: TableDef, index_def: IndexDef) -> tuple[str, ...]:
        return table.key_types(index_def.columns)

    def _key(self, table: TableDef, index_def: IndexDef, row: tuple) -> tuple:
        return tuple(row[table.column_index(column)] for column in index_def.columns)

    def _wrap_unique(self, index_def: IndexDef, exc: SqlError) -> SqlError:
        if exc.sqlstate == sql_errors.UNIQUE_VIOLATION:
            name = index_def.constraint_name or index_def.name
            return SqlError(
                sql_errors.UNIQUE_VIOLATION,
                f'duplicate key value violates unique constraint "{name}"',
            )
        return exc

    def insert_row(
        self,
        table: TableDef,
        indexes: Sequence[IndexDef],
        rid: int,
        row: tuple,
    ) -> None:
        for index_def in indexes:
            key = self._key(table, index_def, row)
            try:
                self.gateway.index_insert(
                    index_def.index_id,
                    self.key_types(table, index_def),
                    index_def.unique,
                    key,
                    rid,
                )
            except SqlError as exc:
                raise self._wrap_unique(index_def, exc) from None

    def delete_row(
        self,
        table: TableDef,
        indexes: Sequence[IndexDef],
        rid: int,
        row: tuple,
    ) -> None:
        for index_def in indexes:
            key = self._key(table, index_def, row)
            self.gateway.index_delete(
                index_def.index_id,
                self.key_types(table, index_def),
                index_def.unique,
                key,
                rid,
            )

    def update_row(
        self,
        table: TableDef,
        indexes: Sequence[IndexDef],
        rid: int,
        old_row: tuple,
        new_row: tuple,
    ) -> None:
        for index_def in indexes:
            old_key = self._key(table, index_def, old_row)
            new_key = self._key(table, index_def, new_row)
            if old_key == new_key:
                continue
            key_types = self.key_types(table, index_def)
            self.gateway.index_delete(
                index_def.index_id,
                key_types,
                index_def.unique,
                old_key,
                rid,
            )
            try:
                self.gateway.index_insert(
                    index_def.index_id,
                    key_types,
                    index_def.unique,
                    new_key,
                    rid,
                )
            except SqlError as exc:
                raise self._wrap_unique(index_def, exc) from None

    def populate_new_index(
        self,
        table: TableDef,
        index_def: IndexDef,
        rid_rows: Iterable[tuple[int, tuple]],
    ) -> None:
        key_types = self.key_types(table, index_def)
        entries = [
            (self._key(table, index_def, row), rid) for rid, row in rid_rows
        ]
        if not entries:
            return
        try:
            self.gateway.index_insert_many(
                index_def.index_id,
                key_types,
                index_def.unique,
                entries,
            )
        except SqlError as exc:
            raise self._wrap_unique(index_def, exc) from None
