"""Protocol dispatcher: request validation, session/gate orchestration and errors."""

from __future__ import annotations

import logging
from typing import Any

from db_service.common.errors import AppError, FatalStorageError, ProtocolError, SqlError
from db_service.protocol import codes
from db_service.protocol import schemas
from db_service.result.encoder import encode_result
from db_service.session.tx_state import TxState
from db_service.sql.lexer import split_statements, split_statements_reporting
from db_service.security.privileges import Principal

_logger = logging.getLogger("db_service.dispatcher")


class Dispatcher:
    def __init__(self, service: Any) -> None:
        self.service = service
        self.config = service.config
        self.state = service.state
        self.sessions = service.sessions
        self.gate = service.gate

    # -- errors --------------------------------------------------------
    def invalid_request(
        self, message: str, session_id: str | None = None
    ) -> AppError:
        return AppError(
            code=codes.INVALID_REQUEST,
            message=message,
            http_status=400,
            tx_state=self.sessions.peek_tx_state(session_id),
        )

    def internal_error(self, exc: BaseException) -> AppError:
        _logger.error(
            "internal service failure: %s",
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        try:
            self.service.handle_fatal(str(exc) or type(exc).__name__)
        except Exception:
            _logger.exception("failed to notify service of fatal failure")
        return AppError(
            code=codes.INTERNAL_ERROR,
            message="Internal server error",
            http_status=500,
            sqlstate=None,
            tx_state=None,
        )

    def service_unavailable(self, tx_state: str | None = None) -> AppError:
        return AppError(
            code=codes.SERVICE_UNAVAILABLE,
            message="Service is not ready",
            http_status=503,
            tx_state=tx_state,
        )

    # -- health --------------------------------------------------------
    def health(self) -> dict:
        if not self.state.is_ready:
            raise self.service_unavailable()
        return {
            "status": "ok",
            "protocol_version": codes.PROTOCOL_VERSION,
            "limits": self.config.limits_payload(),
        }

    # -- sessions ------------------------------------------------------
    def create_session(self, body: Any) -> dict:
        if not self.state.is_ready:
            raise self.service_unavailable()
        try:
            client_name = schemas.validate_create_session(body)
        except ProtocolError as exc:
            raise self.invalid_request(exc.message) from None
        session = self.sessions.create(
            client_name,
            current_user="wkg_admin",
            roles=["wkg_admin"],
            principal=Principal("wkg_admin", frozenset({"wkg_admin"}), True),
            authenticated=False,
        )
        return {
            "session_id": session.session_id,
            "protocol_version": codes.PROTOCOL_VERSION,
            "tx_state": session.tx_state.value,
        }

    def delete_session(self, session_id: str) -> None:
        if self.sessions.get(session_id) is None:
            raise AppError(
                code=codes.SESSION_NOT_FOUND,
                message="Session not found",
                http_status=404,
                tx_state=None,
            )
        session, reason = self.sessions.try_start(session_id)
        if session is None:
            if reason == "busy":
                raise AppError(
                    code=codes.SESSION_BUSY,
                    message="Session already has an execution request in progress",
                    http_status=409,
                    tx_state=self.sessions.peek_tx_state(session_id),
                )
            raise AppError(
                code=codes.SESSION_NOT_FOUND,
                message="Session not found",
                http_status=404,
                tx_state=None,
            )
        try:
            try:
                if session.tx_state is not TxState.NONE:
                    self.service.tx_manager.rollback_session(session)
            except AppError:
                raise
            except FatalStorageError as exc:
                raise self.internal_error(exc) from None
            except Exception as exc:
                # A ROLLBACK failure is an internal failure, never a successful
                # deletion and never an ordinary SQL error.
                raise self.internal_error(exc) from None
            self.sessions.remove(session)
            self.gate.release(session_id)
        finally:
            self.sessions.finish_request(session)

    # -- execute -------------------------------------------------------
    def execute(self, session_id: str, body: Any) -> dict:
        try:
            payload = schemas.validate_execute(body, self.config)
        except ProtocolError as exc:
            raise self.invalid_request(exc.message, session_id) from None
        session, reason = self._begin_request(session_id)
        try:
            if not self.gate.try_acquire(session_id):
                raise AppError(
                    code=codes.DB_BUSY,
                    message="Database execution is owned by another session",
                    http_status=409,
                    tx_state=session.tx_state.value,
                    headers={"Retry-After": "1"},
                )
            try:
                try:
                    statements = split_statements(payload["sql"])
                except SqlError as exc:
                    self._mark_sql_failure(session)
                    raise self._sql_app_error(exc, session) from None
                if len(statements) != 1:
                    raise AppError(
                        code=codes.INVALID_REQUEST,
                        message="/execute requires exactly one non-empty SQL statement",
                        http_status=400,
                        tx_state=session.tx_state.value,
                    )
                try:
                    result = self.service.tx_manager.execute_tokens(
                        session, statements[0], payload["params"]
                    )
                except SqlError as exc:
                    raise self._sql_app_error(exc, session) from None
                return encode_result(
                    result,
                    max_rows=payload["max_rows"],
                    include_tx_state=True,
                    tx_state=session.tx_state.value,
                )
            except AppError:
                raise
            except FatalStorageError as exc:
                raise self.internal_error(exc) from None
            except Exception as exc:
                raise self.internal_error(exc) from None
            finally:
                if session.tx_state is TxState.NONE:
                    self.gate.release(session_id)
        finally:
            self.sessions.finish_request(session)

    # -- script --------------------------------------------------------
    def script(self, session_id: str, body: Any) -> dict:
        try:
            payload = schemas.validate_script(body, self.config)
        except ProtocolError as exc:
            raise self.invalid_request(exc.message, session_id) from None
        session, reason = self._begin_request(session_id)
        try:
            if not self.gate.try_acquire(session_id):
                raise AppError(
                    code=codes.DB_BUSY,
                    message="Database execution is owned by another session",
                    http_status=409,
                    tx_state=session.tx_state.value,
                    headers={"Retry-After": "1"},
                )
            try:
                statements, lex_error, lex_index = split_statements_reporting(
                    payload["sql"]
                )
                if lex_error is not None:
                    self._mark_sql_failure(session)
                    raise AppError(
                        code=codes.SQL_ERROR,
                        message=lex_error.message,
                        http_status=400,
                        sqlstate=lex_error.sqlstate,
                        tx_state=session.tx_state.value,
                        statement_index=lex_index if lex_index is not None else 0,
                    ) from None
                if not statements:
                    raise AppError(
                        code=codes.INVALID_REQUEST,
                        message="/script requires at least one non-empty SQL statement",
                        http_status=400,
                        tx_state=session.tx_state.value,
                    )
                results: list[dict] = []
                for index, tokens in enumerate(statements):
                    try:
                        result = self.service.tx_manager.execute_tokens(
                            session, tokens, []
                        )
                    except SqlError as exc:
                        raise AppError(
                            code=codes.SQL_ERROR,
                            message=exc.message,
                            http_status=400,
                            sqlstate=exc.sqlstate,
                            tx_state=session.tx_state.value,
                            statement_index=index,
                        ) from None
                    results.append(
                        encode_result(
                            result,
                            max_rows=payload["max_rows"],
                            include_tx_state=False,
                        )
                    )
                return {"results": results, "tx_state": session.tx_state.value}
            except AppError:
                raise
            except FatalStorageError as exc:
                raise self.internal_error(exc) from None
            except Exception as exc:
                raise self.internal_error(exc) from None
            finally:
                if session.tx_state is TxState.NONE:
                    self.gate.release(session_id)
        finally:
            self.sessions.finish_request(session)

    # -- helpers -------------------------------------------------------
    def _begin_request(self, session_id: str):
        if self.sessions.get(session_id) is None:
            raise AppError(
                code=codes.SESSION_NOT_FOUND,
                message="Session not found",
                http_status=404,
                tx_state=None,
            )
        session, reason = self.sessions.try_start(session_id)
        if session is None:
            if reason == "busy":
                raise AppError(
                    code=codes.SESSION_BUSY,
                    message="Session already has an execution request in progress",
                    http_status=409,
                    tx_state=self.sessions.peek_tx_state(session_id),
                )
            raise AppError(
                code=codes.SESSION_NOT_FOUND,
                message="Session not found",
                http_status=404,
                tx_state=None,
            )
        return session, None

    @staticmethod
    def _mark_sql_failure(session: Any) -> None:
        if session.tx_state is TxState.ACTIVE:
            session.tx_state = TxState.ABORTED

    @staticmethod
    def _sql_app_error(exc: SqlError, session: Any) -> AppError:
        return AppError(
            code=codes.SQL_ERROR,
            message=exc.message,
            http_status=400,
            sqlstate=exc.sqlstate,
            tx_state=session.tx_state.value,
        )
