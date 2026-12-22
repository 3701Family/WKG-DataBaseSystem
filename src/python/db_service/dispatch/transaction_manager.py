"""Session transaction state machine and Engine transaction boundaries."""

from __future__ import annotations

from typing import Any

from db_service.catalog.models import Catalog
from db_service.common.errors import SqlError
from db_service.result.encoder import ExecutionResult
from db_service.session.session import Session
from db_service.session.tx_state import TxState
from db_service.sql import sql_errors
from db_service.sql.executor import SqlExecutor
from db_service.sql.lexer import Token
from db_service.sql.nodes import TxStmt
from db_service.sql.parser import parse_statement
from db_service.storage.engine_gateway import EngineGateway


def _command() -> ExecutionResult:
    return ExecutionResult(kind="command", affected_rows=None)


class TransactionManager:
    def __init__(
        self,
        catalog: Catalog,
        gateway: EngineGateway,
        executor: SqlExecutor,
    ) -> None:
        self.catalog = catalog
        self.gateway = gateway
        self.executor = executor

    # -- public entry points ------------------------------------------
    def execute_tokens(
        self, session: Session, tokens: list[Token], params: list[Any]
    ) -> ExecutionResult:
        if session.tx_state is TxState.ABORTED:
            return self._execute_aborted(session, tokens, params)
        try:
            ast = parse_statement(tokens)
            validate_param_refs(tokens, params)
            if isinstance(ast, TxStmt):
                return self._handle_tx(session, ast)
            if session.tx_state is TxState.NONE:
                return self._autocommit(session, ast, params)
            return self._execute_in_active(session, ast, params)
        except SqlError:
            if session.tx_state is TxState.ACTIVE:
                session.tx_state = TxState.ABORTED
            raise

    def rollback_session(self, session: Session) -> None:
        """Roll back an active/aborted session (used by DELETE and shutdown)."""

        if session.tx_state is TxState.NONE:
            return
        self.gateway.rollback()
        self._restore_after_rollback(session)

    # -- aborted state -------------------------------------------------
    def _execute_aborted(
        self, session: Session, tokens: list[Token], params: list[Any]
    ) -> ExecutionResult:
        try:
            ast = parse_statement(tokens)
        except SqlError:
            raise SqlError(
                sql_errors.IN_FAILED_SQL_TRANSACTION,
                "current transaction is aborted, commands ignored until end of "
                "transaction block",
            ) from None
        if isinstance(ast, TxStmt) and ast.kind == "rollback":
            validate_param_refs(tokens, params)
            return self._handle_tx(session, ast)
        raise SqlError(
            sql_errors.IN_FAILED_SQL_TRANSACTION,
            "current transaction is aborted, commands ignored until end of "
            "transaction block",
        )

    # -- transaction commands -----------------------------------------
    def _handle_tx(self, session: Session, ast: TxStmt) -> ExecutionResult:
        if ast.kind == "begin":
            if session.tx_state is TxState.NONE:
                self.gateway.begin()
                session.catalog_snapshot = self.catalog.clone()
                session.tx_state = TxState.ACTIVE
            # In active state BEGIN/START TRANSACTION is a harmless no-op.
            return _command()
        if ast.kind == "commit":
            if session.tx_state is TxState.NONE:
                return _command()
            if session.tx_state is TxState.ABORTED:
                raise SqlError(
                    sql_errors.IN_FAILED_SQL_TRANSACTION,
                    "current transaction is aborted, cannot COMMIT",
                )
            self.gateway.commit()
            session.tx_state = TxState.NONE
            session.catalog_snapshot = None
            return _command()
        if ast.kind == "rollback":
            if session.tx_state is TxState.NONE:
                return _command()
            self.gateway.rollback()
            self._restore_after_rollback(session)
            return _command()
        raise SqlError(
            sql_errors.FEATURE_NOT_SUPPORTED,
            f"transaction command {ast.kind} is not supported",
        )

    # -- statement execution ------------------------------------------
    def _autocommit(
        self, session: Session, ast: Any, params: list[Any]
    ) -> ExecutionResult:
        self.gateway.begin()
        try:
            result = self.executor.execute(ast, params)
        except SqlError:
            # A failed autocommit statement rolls back its whole physical
            # transaction; all validation-class native errors are non-fatal.
            self.gateway.rollback()
            self.gateway.invalidate_handles()
            raise
        self.gateway.commit()
        return result

    def _execute_in_active(
        self, session: Session, ast: Any, params: list[Any]
    ) -> ExecutionResult:
        # On SqlError the caller marks the session aborted and keeps the
        # Engine transaction open for the client's later ROLLBACK.
        return self.executor.execute(ast, params)

    def _restore_after_rollback(self, session: Session) -> None:
        snapshot = session.catalog_snapshot
        try:
            if snapshot is not None:
                self.catalog.replace(snapshot)
        finally:
            session.catalog_snapshot = None
            session.tx_state = TxState.NONE
            self.gateway.invalidate_handles()


def validate_param_refs(tokens: list[Token], params: list[Any]) -> None:
    """Validate ``$n`` numbering and parameter count before execution."""

    max_reference = 0
    for token in tokens:
        if token.kind != "PARAM":
            continue
        try:
            number = int(token.value, 10)
        except (TypeError, ValueError):
            raise SqlError(
                sql_errors.UNDEFINED_PARAMETER,
                "invalid parameter reference",
            ) from None
        if number <= 0:
            raise SqlError(
                sql_errors.UNDEFINED_PARAMETER,
                f"there is no parameter ${number}",
            )
        if number > max_reference:
            max_reference = number
    if len(params) != max_reference:
        if max_reference == 0:
            message = (
                f"bind message supplies {len(params)} parameters, "
                "but the statement requires none"
            )
        else:
            message = (
                f"bind message supplies {len(params)} parameters, "
                f"but the statement requires {max_reference}"
            )
        raise SqlError(sql_errors.PROTOCOL_VIOLATION, message)
