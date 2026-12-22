"""Cache of native TableStore / BPlusTreeIndex handles.

Handles are opaque objects passed through by the EngineGateway.  They are
invalidated explicitly after rollback or object drops because the C++ contracts
say rolled-back new objects and dropped objects never revive their old handles.
"""

from __future__ import annotations

from typing import Any, Mapping, Iterable


class HandleRegistry:
    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._tables: dict[int, Any] = {}
        self._indexes: dict[int, Any] = {}

    # -- table handles -------------------------------------------------
    def get_table(self, table_id: int, column_types: Iterable[str]) -> Any:
        handle = self._tables.get(table_id)
        if handle is None or handle.is_closed:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            handle = self._engine.open_table(table_id, list(column_types))
            self._tables[table_id] = handle
        return handle

    def adopt_table(self, table_id: int, handle: Any) -> Any:
        previous = self._tables.pop(table_id, None)
        if previous is not None and previous is not handle:
            try:
                previous.close()
            except Exception:
                pass
        self._tables[table_id] = handle
        return handle

    def close_table(self, table_id: int) -> None:
        handle = self._tables.pop(table_id, None)
        if handle is not None and not handle.is_closed:
            handle.close()

    # -- index handles -------------------------------------------------
    def get_index(self, index_id: int, key_types: Iterable[str], unique: bool) -> Any:
        handle = self._indexes.get(index_id)
        if handle is None or handle.is_closed:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            handle = self._engine.open_index(
                index_id, list(key_types), unique=bool(unique)
            )
            self._indexes[index_id] = handle
        return handle

    def adopt_index(self, index_id: int, handle: Any) -> Any:
        previous = self._indexes.pop(index_id, None)
        if previous is not None and previous is not handle:
            try:
                previous.close()
            except Exception:
                pass
        self._indexes[index_id] = handle
        return handle

    def close_index(self, index_id: int) -> None:
        handle = self._indexes.pop(index_id, None)
        if handle is not None and not handle.is_closed:
            handle.close()

    # -- bulk lifetime -------------------------------------------------
    def close_all(self, *, swallow: bool = True) -> None:
        handles = list(self._tables.values()) + list(self._indexes.values())
        self._tables.clear()
        self._indexes.clear()
        for handle in handles:
            try:
                if not handle.is_closed:
                    handle.close()
            except Exception:
                if not swallow:
                    raise

    def invalidate_all(self) -> None:
        self.close_all(swallow=True)

    @property
    def table_ids(self) -> tuple[int, ...]:
        return tuple(self._tables)

    @property
    def index_ids(self) -> tuple[int, ...]:
        return tuple(self._indexes)

    def table_is_open(self, table_id: int) -> bool:
        handle = self._tables.get(table_id)
        return handle is not None and not handle.is_closed

    def index_is_open(self, index_id: int) -> bool:
        handle = self._indexes.get(index_id)
        return handle is not None and not handle.is_closed
