"""Translate stable ``HotpathError.code`` values into Python error types.

This module intentionally does not import ``db_hotpath``.  Only
``engine_gateway`` is allowed to touch the extension module.
"""

from __future__ import annotations

from db_service.common.errors import FatalStorageError, SqlError

FATAL_CODES = frozenset({"IO_ERROR", "INTERNAL_ERROR", "CLOSED"})

# Only non-fatal, context-free SQLSTATEs are mapped here.  Callers with more
# SQL context (for example an index maintainer knowing the constraint name)
# may wrap the resulting SqlError with a more specific message.
_NON_FATAL_SQLSTATES = {
    "UNIQUE_VIOLATION": "23505",
    "TYPE_ERROR": "22P02",
    "NOT_FOUND": "42P01",
    "RESOURCE_EXHAUSTED": "53200",
    "INVALID_ARGUMENT": "22023",
    "ALREADY_EXISTS": "42P07",
    "SCHEMA_MISMATCH": "42804",
    "NO_ACTIVE_TRANSACTION": "25P01",
    "TRANSACTION_ALREADY_ACTIVE": "25001",
    "DATA_DIR_IN_USE": "55006",
}


def translate_hotpath_error(
    code: str,
    message: str,
    *,
    engine_closed: bool,
    force_fatal: bool = False,
    operation: str = "storage operation",
) -> Exception:
    """Return the Python exception corresponding to a native error.

    I/O and internal failures (and every error observed while the Engine is
    already closed) are terminal.  The caller is responsible for remembering
    that the Engine is unusable and informing the service layer.
    """

    if force_fatal or engine_closed or code in FATAL_CODES:
        return FatalStorageError(f"{operation}: {code}: {message}")
    sqlstate = _NON_FATAL_SQLSTATES.get(code)
    if sqlstate is None:
        # Unknown native failure codes cannot safely be reported as ordinary
        # SQL errors.  Treat them as an internal failure.
        return FatalStorageError(f"{operation}: unexpected native error {code}: {message}")
    return SqlError(sqlstate, message or f"{operation} failed ({code})")
