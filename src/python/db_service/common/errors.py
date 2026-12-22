"""Error types shared by the database service layers.

Only stable error properties (codes, SQLSTATEs and protocol shapes) belong
here.  Error messages are diagnostic text and are never parsed for control
flow.
"""

from __future__ import annotations

from typing import Mapping


class SqlError(Exception):
    """A SQL-level failure while the storage engine is still usable.

    ``sqlstate`` is a five character PostgreSQL-style SQLSTATE.  The session
    transaction manager decides whether such an error aborts an explicit
    transaction.
    """

    def __init__(self, sqlstate: str, message: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.message = message


class FatalStorageError(Exception):
    """The storage engine can no longer be used safely.

    This deliberately is not a ``SqlError``: the protocol maps it to
    ``INTERNAL_ERROR`` / HTTP 500, invalidates all sessions and makes
    ``/health`` return 503.
    """


class ConsistencyError(Exception):
    """The physical store and the Python data dictionary disagree."""


class ProtocolError(Exception):
    """The HTTP/JSON request does not match the protocol shape.

    Protocol-shape failures return ``INVALID_REQUEST`` and never mutate a
    session transaction state.
    """

    def __init__(self, message: str, code: str = "INVALID_REQUEST") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AppError(Exception):
    """A fully classified protocol error ready for the HTTP response."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        http_status: int,
        sqlstate: str | None = None,
        tx_state: str | None = None,
        statement_index: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.sqlstate = sqlstate
        self.tx_state = tx_state
        self.statement_index = statement_index
        self.headers = dict(headers or {})

    def error_body(self) -> dict:
        error: dict = {
            "code": self.code,
            "sqlstate": self.sqlstate,
            "message": self.message,
            "tx_state": self.tx_state,
        }
        if self.statement_index is not None:
            error["statement_index"] = self.statement_index
        return {"error": error}
