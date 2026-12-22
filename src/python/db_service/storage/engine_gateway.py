"""The only module allowed to import the C++ ``db_hotpath`` extension.

All native calls are serialized by a short engine-level ``RLock``.  Logical
ownership across HTTP requests belongs to ``ExecutionGate``; this lock is
never held while waiting for a request or across requests.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from typing import Any

import db_hotpath as _hotpath

from db_service.common.errors import FatalStorageError, SqlError
from db_service.storage.handle_registry import HandleRegistry
from db_service.storage.hotpath_error_map import translate_hotpath_error

if getattr(_hotpath, "API_VERSION", None) != 2:
    raise ImportError(
        "db_hotpath API_VERSION must be 2 (WAL/recovery capable), got "
        f"{getattr(_hotpath, 'API_VERSION', None)!r}"
    )

_CAPABILITIES = tuple(getattr(_hotpath, "CAPABILITIES", ()))
if "crash_recovery" not in _CAPABILITIES:
    raise ImportError(
        "db_hotpath API v2 build does not advertise required crash_recovery"
    )

_HotpathError = _hotpath.HotpathError
_logger = logging.getLogger("db_service.storage")


class EngineGateway:
    """Owns one native Engine and exposes typed, error-mapped operations."""

    def __init__(
        self,
        engine: Any,
        *,
        on_fatal: Callable[[str], None] | None = None,
    ) -> None:
        self._engine = engine
        self._handles = HandleRegistry(engine)
        self._lock = threading.RLock()
        self._terminal = False
        self._on_fatal = on_fatal
        self._fatal_notified = False

    # -- opening / closing --------------------------------------------
    @classmethod
    def open(
        cls,
        data_dir: str,
        *,
        on_fatal: Callable[[str], None] | None = None,
        encryption_key: bytes | None = None,
    ) -> "EngineGateway":
        engine = _hotpath.Engine.open(
            str(data_dir), encryption_key=encryption_key
        )
        return cls(engine, on_fatal=on_fatal)

    @staticmethod
    def hotpath_capabilities() -> tuple[str, ...]:
        return _CAPABILITIES

    @property
    def recovery_status(self) -> str:
        return str(self._engine.recovery_status)

    @property
    def is_encrypted(self) -> bool:
        return bool(self._engine.is_encrypted)

    def checkpoint(self) -> None:
        self._run("checkpoint", lambda: self._engine.checkpoint())

    @property
    def handles(self) -> HandleRegistry:
        return self._handles

    @property
    def is_terminal_closed(self) -> bool:
        with self._lock:
            return self._terminal or bool(self._engine.is_closed)

    @property
    def in_transaction(self) -> bool:
        with self._lock:
            if self._terminal:
                return False
            return bool(self._engine.in_transaction)

    def _mark_terminal(self, reason: str) -> None:
        with self._lock:
            self._terminal = True
            should_notify = not self._fatal_notified
            self._fatal_notified = True
        if should_notify and self._on_fatal is not None:
            try:
                self._on_fatal(reason)
            except Exception:  # pragma: no cover - notification must not mask failure
                _logger.exception("on_fatal callback failed")

    def _run(
        self,
        operation: str,
        func: Callable[[], Any],
        *,
        force_fatal: bool = False,
    ) -> Any:
        with self._lock:
            if self._terminal:
                raise FatalStorageError(f"{operation}: storage engine is closed")
            try:
                return func()
            except _HotpathError as exc:
                code = str(getattr(exc, "code", "") or "INTERNAL_ERROR")
                message = str(getattr(exc, "message", "") or str(exc))
                try:
                    engine_closed = bool(self._engine.is_closed)
                except Exception:
                    engine_closed = True
                mapped = translate_hotpath_error(
                    code,
                    message,
                    engine_closed=engine_closed,
                    force_fatal=force_fatal,
                    operation=operation,
                )
                if isinstance(mapped, FatalStorageError):
                    self._mark_terminal(str(mapped))
                raise mapped from None

    def close(self, *, swallow: bool = False) -> None:
        """Close handles then the Engine.  The Engine is always logically closed."""

        with self._lock:
            error: FatalStorageError | None = None
            try:
                self._handles.close_all()
            except Exception as exc:
                error = FatalStorageError(f"closing handles failed: {exc}")
            if not self._terminal:
                try:
                    self._engine.close()
                except _HotpathError as exc:
                    error = FatalStorageError(
                        f"engine close failed: {getattr(exc, 'code', 'INTERNAL_ERROR')}: "
                        f"{getattr(exc, 'message', str(exc))}"
                    )
                except Exception as exc:
                    error = FatalStorageError(f"engine close failed: {exc}")
                finally:
                    self._mark_terminal("engine closed")
            if error is not None and not swallow:
                raise error

    def _call(self, operation: str, func: Callable[[], Any], *, fatal: bool = False) -> Any:
        return self._run(operation, func, force_fatal=fatal)

    # -- transactions --------------------------------------------------
    def begin(self) -> None:
        self._call("begin", self._engine.begin, fatal=True)

    def commit(self) -> None:
        self._call("commit", self._engine.commit, fatal=True)

    def rollback(self) -> None:
        self._call("rollback", self._engine.rollback, fatal=True)

    # -- physical catalog operations ----------------------------------
    def list_table_ids(self) -> tuple[int, ...]:
        return tuple(self._call("list_table_ids", self._engine.list_table_ids))

    def list_index_ids(self) -> tuple[int, ...]:
        return tuple(self._call("list_index_ids", self._engine.list_index_ids))

    def create_table(self, table_id: int, column_types: Sequence[str]) -> None:
        types = tuple(column_types)

        def action() -> None:
            handle = self._engine.create_table(table_id, list(types))
            self._handles.adopt_table(table_id, handle)

        self._call("create_table", action)

    def open_table(self, table_id: int, column_types: Sequence[str]) -> None:
        types = tuple(column_types)
        self._call(
            "open_table", lambda: self._handles.get_table(table_id, types)
        )

    def drop_table(self, table_id: int) -> None:
        def action() -> None:
            self._handles.close_table(table_id)
            self._engine.drop_table(table_id)

        self._call("drop_table", action)

    def create_index(
        self, index_id: int, key_types: Sequence[str], unique: bool
    ) -> None:
        key_types_tuple = tuple(key_types)

        def action() -> None:
            handle = self._engine.create_index(
                index_id, list(key_types_tuple), unique=bool(unique)
            )
            self._handles.adopt_index(index_id, handle)

        self._call("create_index", action)

    def open_index(
        self, index_id: int, key_types: Sequence[str], unique: bool
    ) -> None:
        key_types_tuple = tuple(key_types)
        self._call(
            "open_index",
            lambda: self._handles.get_index(index_id, key_types_tuple, bool(unique)),
        )

    def drop_index(self, index_id: int) -> None:
        def action() -> None:
            self._handles.close_index(index_id)
            self._engine.drop_index(index_id)

        self._call("drop_index", action)

    # -- startup probes (inspect native error codes internally) --------
    def probe_table(self, table_id: int, column_types: Sequence[str]) -> str:
        """Return ``ok``, ``not_found`` or ``mismatch`` for startup checks."""

        types = list(column_types)

        def action() -> str:
            try:
                handle = self._engine.open_table(table_id, types)
            except _HotpathError as exc:
                code = getattr(exc, "code", "")
                if code == "NOT_FOUND":
                    return "not_found"
                if code == "SCHEMA_MISMATCH":
                    return "mismatch"
                raise
            try:
                handle.close()
            except Exception:
                pass
            return "ok"

        return self._call("probe_table", action)

    def probe_index(
        self, index_id: int, key_types: Sequence[str], unique: bool
    ) -> str:
        types = list(key_types)

        def action() -> str:
            try:
                handle = self._engine.open_index(
                    index_id, types, unique=bool(unique)
                )
            except _HotpathError as exc:
                code = getattr(exc, "code", "")
                if code == "NOT_FOUND":
                    return "not_found"
                if code == "SCHEMA_MISMATCH":
                    return "mismatch"
                raise
            try:
                handle.close()
            except Exception:
                pass
            return "ok"

        return self._call("probe_index", action)

    # -- TableStore wrappers ------------------------------------------
    def table_insert(
        self, table_id: int, column_types: Sequence[str], row: tuple
    ) -> int:
        types = tuple(column_types)
        return int(
            self._call(
                "table.insert",
                lambda: self._handles.get_table(table_id, types).insert(row),
            )
        )

    def table_insert_many(
        self, table_id: int, column_types: Sequence[str], rows: Sequence[tuple]
    ) -> tuple[int, ...]:
        types = tuple(column_types)
        return tuple(
            self._call(
                "table.insert_many",
                lambda: self._handles.get_table(table_id, types).insert_many(rows),
            )
        )

    def table_get(
        self, table_id: int, column_types: Sequence[str], rid: int
    ) -> tuple | None:
        types = tuple(column_types)
        result = self._call(
            "table.get",
            lambda: self._handles.get_table(table_id, types).get(rid),
        )
        return None if result is None else tuple(result)

    def table_get_many(
        self,
        table_id: int,
        column_types: Sequence[str],
        rids: Sequence[int],
    ) -> tuple[tuple | None, ...]:
        types = tuple(column_types)
        result = self._call(
            "table.get_many",
            lambda: self._handles.get_table(table_id, types).get_many(rids),
        )
        return tuple(None if row is None else tuple(row) for row in result)

    def table_update(
        self,
        table_id: int,
        column_types: Sequence[str],
        rid: int,
        row: tuple,
    ) -> bool:
        types = tuple(column_types)
        return bool(
            self._call(
                "table.update",
                lambda: self._handles.get_table(table_id, types).update(rid, row),
            )
        )

    def table_delete(
        self, table_id: int, column_types: Sequence[str], rid: int
    ) -> bool:
        types = tuple(column_types)
        return bool(
            self._call(
                "table.delete",
                lambda: self._handles.get_table(table_id, types).delete(rid),
            )
        )

    def table_scan(
        self,
        table_id: int,
        column_types: Sequence[str],
        *,
        after_rid: int | None = None,
        limit: int | None = None,
    ) -> tuple[tuple[int, tuple], ...]:
        types = tuple(column_types)
        raw = self._call(
            "table.scan",
            lambda: self._handles.get_table(table_id, types).scan(
                after_rid=after_rid, limit=limit
            ),
        )
        return tuple((int(rid), tuple(row)) for rid, row in raw)

    def table_count(self, table_id: int, column_types: Sequence[str]) -> int:
        types = tuple(column_types)
        return int(
            self._call(
                "table.count",
                lambda: self._handles.get_table(table_id, types).count(),
            )
        )

    # -- BPlusTreeIndex wrappers --------------------------------------
    def index_insert(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        key: tuple,
        rid: int,
    ) -> None:
        types = tuple(key_types)
        self._call(
            "index.insert",
            lambda: self._handles.get_index(index_id, types, bool(unique)).insert(key, rid),
        )

    def index_insert_many(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        entries: Sequence[tuple[tuple, int]],
    ) -> None:
        types = tuple(key_types)
        self._call(
            "index.insert_many",
            lambda: self._handles.get_index(index_id, types, bool(unique)).insert_many(
                entries
            ),
        )

    def index_delete(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        key: tuple,
        rid: int,
    ) -> bool:
        types = tuple(key_types)
        return bool(
            self._call(
                "index.delete",
                lambda: self._handles.get_index(index_id, types, bool(unique)).delete(
                    key, rid
                ),
            )
        )

    def index_lookup(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        key: tuple,
        *,
        limit: int | None = None,
    ) -> tuple[int, ...]:
        types = tuple(key_types)
        return tuple(
            self._call(
                "index.lookup",
                lambda: self._handles.get_index(index_id, types, bool(unique)).lookup(
                    key, limit=limit
                ),
            )
        )

    def index_prefix_lookup(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        prefix: tuple,
        *,
        limit: int | None = None,
    ) -> tuple[int, ...]:
        types = tuple(key_types)
        return tuple(
            self._call(
                "index.prefix_lookup",
                lambda: self._handles.get_index(
                    index_id, types, bool(unique)
                ).prefix_lookup(prefix, limit=limit),
            )
        )

    def index_prefix_range(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        prefix_len: int,
        low: tuple | None = None,
        high: tuple | None = None,
        *,
        low_inclusive: bool = True,
        high_inclusive: bool = False,
        limit: int | None = None,
    ) -> tuple[int, ...]:
        types = tuple(key_types)
        return tuple(
            self._call(
                "index.prefix_range",
                lambda: self._handles.get_index(
                    index_id, types, bool(unique)
                ).prefix_range(
                    prefix_len,
                    low,
                    high,
                    low_inclusive=low_inclusive,
                    high_inclusive=high_inclusive,
                    limit=limit,
                ),
            )
        )

    def index_range(
        self,
        index_id: int,
        key_types: Sequence[str],
        unique: bool,
        low: tuple | None = None,
        high: tuple | None = None,
        *,
        low_inclusive: bool = True,
        high_inclusive: bool = False,
        limit: int | None = None,
    ) -> tuple[int, ...]:
        types = tuple(key_types)
        return tuple(
            self._call(
                "index.range",
                lambda: self._handles.get_index(
                    index_id, types, bool(unique)
                ).range(
                    low,
                    high,
                    low_inclusive=low_inclusive,
                    high_inclusive=high_inclusive,
                    limit=limit,
                ),
            )
        )

    # -- native sorting ------------------------------------------------
    def sort_indices(
        self,
        keys: Sequence[tuple],
        fields: Sequence[tuple[bool, bool | None]],
        *,
        limit: int | None = None,
    ) -> tuple[int, ...]:
        native_fields = [
            _hotpath.SortField(descending=bool(desc), nulls_first=nulls_first)
            for desc, nulls_first in fields
        ]
        return tuple(
            self._call(
                "sort_indices",
                lambda: _hotpath.sort_indices(keys, native_fields, limit=limit),
            )
        )

    def invalidate_handles(self) -> None:
        with self._lock:
            self._handles.invalidate_all()
