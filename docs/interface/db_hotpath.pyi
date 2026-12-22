"""Type contract for the C++ acceleration module ``db_hotpath`` (API v1).

The database framework, SQL layer, data dictionary and all policy decisions
are implemented in Python.  This extension only provides native storage and
high-performance algorithms: table records, B+ tree indexes, and sorting.
Both timezone-aware ``TIMESTAMP`` and timezone-naive ``TIMESTAMP_NTZ`` values
are represented by Python ``datetime.datetime``.

This file is a typing stub, not a runtime implementation.  Behavioral rules
are specified in ``docs/Python-Cpp_InterfaceDesign.md``.
"""

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, TypeAlias

API_VERSION: int
ENGINE_VERSION: str

TypeCode: TypeAlias = Literal[
    "BOOL", "INT", "DECIMAL", "TEXT", "DATE", "TIMESTAMP", "TIMESTAMP_NTZ", "BYTES"
]
Scalar: TypeAlias = None | bool | int | Decimal | str | bytes | date | datetime
Row: TypeAlias = tuple[Scalar, ...]
Key: TypeAlias = tuple[Scalar, ...]


class HotpathError(Exception):
    """A native database-operation failure after Python arguments were bound.

    Python-level binding mistakes (wrong argument count or un-convertible
    Python argument types) can still raise TypeError; callers treat those as
    programming errors, not as database errors.
    """

    code: str
    message: str


class SortField:
    """One ORDER BY key: direction and NULL placement."""

    @property
    def descending(self) -> bool: ...
    @property
    def nulls_first(self) -> bool | None: ...
    def __init__(
        self, descending: bool = False, nulls_first: bool | None = None
    ) -> None: ...


class Engine:
    @staticmethod
    def open(data_dir: str) -> Engine: ...
    def close(self) -> None: ...
    @property
    def is_closed(self) -> bool: ...
    @property
    def in_transaction(self) -> bool: ...

    def begin(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...

    def create_table(
        self, table_id: int, column_types: Sequence[str]
    ) -> TableStore: ...
    def open_table(
        self, table_id: int, column_types: Sequence[str]
    ) -> TableStore: ...
    def drop_table(self, table_id: int) -> None: ...

    def create_index(
        self,
        index_id: int,
        key_types: Sequence[str],
        *,
        unique: bool = False,
    ) -> BPlusTreeIndex: ...
    def open_index(
        self,
        index_id: int,
        key_types: Sequence[str],
        *,
        unique: bool = False,
    ) -> BPlusTreeIndex: ...
    def drop_index(self, index_id: int) -> None: ...
    def list_table_ids(self) -> tuple[int, ...]: ...
    def list_index_ids(self) -> tuple[int, ...]: ...


class TableStore:
    @property
    def table_id(self) -> int: ...
    @property
    def column_types(self) -> tuple[str, ...]: ...
    @property
    def is_closed(self) -> bool: ...

    def insert(self, row: Row) -> int: ...
    def insert_many(self, rows: Sequence[Row]) -> tuple[int, ...]: ...
    def get(self, rid: int) -> Row | None: ...
    def get_many(self, rids: Sequence[int]) -> tuple[Row | None, ...]: ...
    def update(self, rid: int, row: Row) -> bool: ...
    def delete(self, rid: int) -> bool: ...
    def scan(
        self,
        *,
        after_rid: int | None = None,
        limit: int | None = None,
    ) -> tuple[tuple[int, Row], ...]: ...
    def count(self) -> int: ...
    def close(self) -> None: ...


class BPlusTreeIndex:
    @property
    def index_id(self) -> int: ...
    @property
    def key_types(self) -> tuple[str, ...]: ...
    @property
    def unique(self) -> bool: ...
    @property
    def is_closed(self) -> bool: ...

    def insert(self, key: Key, rid: int) -> None: ...
    def insert_many(self, entries: Sequence[tuple[Key, int]]) -> None: ...
    def delete(self, key: Key, rid: int) -> bool: ...
    def lookup(
        self, key: Key, *, limit: int | None = None
    ) -> tuple[int, ...]: ...
    def prefix_lookup(
        self, prefix: Key, *, limit: int | None = None
    ) -> tuple[int, ...]: ...
    def prefix_range(
        self,
        prefix_len: int,
        low: Key | None = None,
        high: Key | None = None,
        *,
        low_inclusive: bool = True,
        high_inclusive: bool = False,
        limit: int | None = None,
    ) -> tuple[int, ...]: ...
    def range(
        self,
        low: Key | None = None,
        high: Key | None = None,
        *,
        low_inclusive: bool = True,
        high_inclusive: bool = False,
        limit: int | None = None,
    ) -> tuple[int, ...]: ...
    def close(self) -> None: ...


def sort_indices(
    keys: Sequence[Key],
    fields: Sequence[SortField],
    *,
    limit: int | None = None,
) -> tuple[int, ...]: ...
