"""Session transaction state machine and Engine transaction boundaries."""

from __future__ import annotations

import copy
from typing import Any

from db_service.catalog.models import Catalog
from db_service.catalog.bootstrap import persist_catalog
from db_service.common.errors import SqlError
from db_service.result.encoder import ExecutionResult, OutputColumn
from db_service.session.session import Session
from db_service.session.tx_state import TxState
from db_service.sql import sql_errors
from db_service.sql.executor import SqlExecutor
from db_service.sql.lexer import Token
from db_service.sql.nodes import (
    AlterTableStmt, CreateFunctionStmt, CreateIndexStmt, CreateSchemaStmt,
    CreateSequenceStmt, CreateTableStmt, CreateTriggerStmt, CreateViewStmt,
    DropFunctionStmt, DropIndexStmt, DropSchemaStmt, DropSequenceStmt,
    DropTableStmt, DropTriggerStmt, DropViewStmt, GrantStmt, RoleStmt,
    SavepointStmt, SetStmt, TxStmt,
)
from db_service.sql.parser import parse_statement
from db_service.storage.engine_gateway import EngineGateway
from db_service.sql.context import ExecutionContext
from db_service.security.privileges import principal_for, principal_for_role, effective_roles


class _Savepoint:
    def __init__(self, name: str, catalog: Catalog, rows: dict[int, list[tuple]]) -> None:
        self.name = name
        self.catalog = catalog
        self.rows = rows


def _command() -> ExecutionResult:
    return ExecutionResult(kind="command", affected_rows=None)


class TransactionManager:
    def __init__(
        self,
        catalog: Catalog,
        gateway: EngineGateway,
        executor: SqlExecutor,
        column_keys: Any | None = None,
    ) -> None:
        self.catalog = catalog
        self.gateway = gateway
        self.executor = executor
        self.column_keys = column_keys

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
            if isinstance(ast, SavepointStmt):
                return self._handle_savepoint(session, ast)
            if isinstance(ast, SetStmt):
                return self._handle_set(session, ast)
            if session.savepoints and isinstance(
                ast,
                (
                    CreateTableStmt, CreateIndexStmt, CreateViewStmt,
                    DropTableStmt, DropIndexStmt, DropViewStmt,
                    CreateSchemaStmt, AlterTableStmt, CreateSequenceStmt,
                    DropSequenceStmt, RoleStmt, GrantStmt,
                    CreateFunctionStmt, DropFunctionStmt,
                    CreateTriggerStmt, DropTriggerStmt,
                ),
            ):
                raise SqlError(
                    sql_errors.FEATURE_NOT_SUPPORTED,
                    "DDL is not allowed while a savepoint is active",
                )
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
        if isinstance(ast, SavepointStmt) and ast.kind == "rollback_to":
            validate_param_refs(tokens, params)
            return self._handle_savepoint(session, ast)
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
                session.savepoints = []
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
            session.savepoints = []
            session.read_only = False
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
            result = self._run_executor(session, ast, params)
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
        return self._run_executor(session, ast, params)

    def _run_executor(self, session: Session, ast: Any, params: list[Any]) -> ExecutionResult:
        context = ExecutionContext(
            principal=session.principal,
            search_path=tuple(session.search_path),
            timezone=session.timezone,
            statement_timeout_ms=session.statement_timeout_ms,
            read_only=(session.tx_state is TxState.ACTIVE and session.read_only),
            column_keys=self.column_keys,
            savepoints_active=bool(session.savepoints),
        )
        context.extra["currvals"] = session.currvals
        self.executor.context = context
        try:
            return self.executor.execute(ast, params)
        finally:
            self.executor.context = None

    def _restore_after_rollback(self, session: Session) -> None:
        snapshot = session.catalog_snapshot
        current_sequences = copy.deepcopy(self.catalog.sequences)
        sequence_values_changed = False
        try:
            if snapshot is not None:
                for name, seq in snapshot.sequences.items():
                    current = current_sequences.get(name)
                    if current is not None and current.next_value != seq.next_value:
                        seq.next_value = current.next_value
                        sequence_values_changed = True
                self.catalog.replace(snapshot)
        finally:
            session.catalog_snapshot = None
            session.savepoints = []
            session.read_only = False
            session.tx_state = TxState.NONE
            self.gateway.invalidate_handles()
        if sequence_values_changed:
            # nextval allocations survive ROLLBACK; persist their counter in a
            # fresh autocommit transaction after the rolled-back one.
            self.gateway.begin()
            persist_catalog(self.gateway, self.catalog)
            self.gateway.commit()
            self.gateway.invalidate_handles()

    # -- savepoints ----------------------------------------------------
    def _snapshot_rows(self) -> dict[int, list[tuple]]:
        result: dict[int, list[tuple]] = {}
        for table in self.catalog.tables.values():
            rows = self.gateway.table_scan(
                table.table_id, table.column_types, after_rid=None, limit=None
            )
            result[table.table_id] = [row for _rid, row in rows]
        return result

    def _handle_savepoint(self, session: Session, ast: SavepointStmt) -> ExecutionResult:
        if ast.kind == "savepoint":
            if session.tx_state is TxState.NONE:
                raise SqlError(sql_errors.NO_ACTIVE_SQL_TRANSACTION, "SAVEPOINT can only be used in transaction blocks")
            if session.tx_state is TxState.ABORTED:
                raise SqlError(sql_errors.IN_FAILED_SQL_TRANSACTION, "current transaction is aborted")
            session.savepoints.append(
                _Savepoint(ast.name, self.catalog.clone(), self._snapshot_rows())
            )
            return _command()
        if ast.kind == "rollback_to":
            if session.tx_state is TxState.NONE:
                raise SqlError(sql_errors.NO_ACTIVE_SQL_TRANSACTION, "ROLLBACK TO SAVEPOINT can only be used in transaction blocks")
            index = next((i for i in range(len(session.savepoints) - 1, -1, -1) if session.savepoints[i].name == ast.name), None)
            if index is None:
                raise SqlError(sql_errors.INVALID_SAVEPOINT, f'savepoint "{ast.name}" does not exist')
            target = session.savepoints[index]
            self._restore_savepoint(target)
            session.savepoints = session.savepoints[: index + 1]
            session.tx_state = TxState.ACTIVE
            return _command()
        if ast.kind == "release":
            if session.tx_state is TxState.NONE:
                raise SqlError(sql_errors.NO_ACTIVE_SQL_TRANSACTION, "RELEASE SAVEPOINT can only be used in transaction blocks")
            if session.tx_state is TxState.ABORTED:
                raise SqlError(sql_errors.IN_FAILED_SQL_TRANSACTION, "current transaction is aborted")
            index = next((i for i in range(len(session.savepoints) - 1, -1, -1) if session.savepoints[i].name == ast.name), None)
            if index is None:
                raise SqlError(sql_errors.INVALID_SAVEPOINT, f'savepoint "{ast.name}" does not exist')
            session.savepoints = session.savepoints[:index]
            return _command()
        raise SqlError(sql_errors.FEATURE_NOT_SUPPORTED, "unsupported savepoint command")

    def _restore_savepoint(self, target: _Savepoint) -> None:
        current_sequences = copy.deepcopy(self.catalog.sequences)
        # Truncate every current table and its indexes inside the open transaction.
        for table in list(self.catalog.tables.values()):
            indexes = self.catalog.indexes_for_table(table.table_id)
            rows = self.gateway.table_scan(
                table.table_id, table.column_types, after_rid=None, limit=None
            )
            for rid, row in rows:
                self.executor.index_maintainer.delete_row(table, indexes, rid, row)
                self.gateway.table_delete(table.table_id, table.column_types, rid)
        # Reinsert the snapshot rows; new RIDs are fine because indexes are rebuilt here.
        for table in target.catalog.tables.values():
            indexes = target.catalog.indexes_for_table(table.table_id)
            for row in target.rows.get(table.table_id, []):
                rid = self.gateway.table_insert(table.table_id, table.column_types, row)
                self.executor.index_maintainer.insert_row(table, indexes, rid, row)
        snapshot = target.catalog.clone()
        snapshot.sequences = current_sequences
        self.catalog.replace(snapshot)

    # -- session parameters -------------------------------------------
    def _show_value(self, session: Session, name: str) -> str:
        if name == "search_path":
            return ",".join(session.search_path)
        if name == "timezone":
            return session.timezone
        if name == "statement_timeout":
            return str(session.statement_timeout_ms)
        raise SqlError(sql_errors.UNDEFINED_OBJECT, f'unrecognized configuration parameter "{name}"')

    def _handle_set(self, session: Session, ast: SetStmt) -> ExecutionResult:
        name = ast.name.lower()
        if ast.is_show:
            value = self._show_value(session, name)
            return ExecutionResult(
                kind="rows",
                columns=[OutputColumn(name, "TEXT", "text")],
                rows=[(value,)],
                affected_rows=None,
            )
        if ast.is_reset:
            if name == "role":
                session.active_role = None
                session.principal = principal_for(self.catalog, session.current_user or "")
                session.roles = sorted(session.principal.roles) if session.principal else []
                return _command()
            if name == "search_path":
                session.search_path = ["public"]
            elif name == "timezone":
                session.timezone = "UTC"
            elif name == "statement_timeout":
                session.statement_timeout_ms = 0
            else:
                raise SqlError(sql_errors.UNDEFINED_OBJECT, f'unrecognized configuration parameter "{name}"')
            return _command()
        if ast.transaction:
            if ast.name == "transaction_read_only":
                session.read_only = bool(ast.value)
            elif ast.name == "transaction_isolation":
                allowed = {"read committed", "repeatable read", "serializable"}
                if str(ast.value).lower() not in allowed:
                    raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, "invalid transaction isolation level")
            return _command()
        if name == "role":
            if ast.value is None:
                session.active_role = None
                refreshed = principal_for(self.catalog, session.current_user or "")
            else:
                requested = str(ast.value)
                login = session.current_user or ""
                if requested not in effective_roles(self.catalog, login):
                    raise SqlError(
                        sql_errors.INSUFFICIENT_PRIVILEGE,
                        f'permission denied to set role "{requested}"',
                    )
                refreshed = principal_for_role(self.catalog, requested)
                if refreshed is None:
                    raise SqlError(sql_errors.UNDEFINED_OBJECT, f'role "{requested}" does not exist')
                session.active_role = requested
            if refreshed is None:
                raise SqlError(sql_errors.INVALID_AUTHORIZATION_SPECIFICATION, "login user no longer exists")
            session.principal = refreshed
            session.roles = sorted(refreshed.roles)
            return _command()
        if name == "search_path":
            schemas = [str(item) for item in ast.value]
            if not schemas or any(item not in self.catalog.schemas for item in schemas):
                raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, "invalid search_path schema")
            session.search_path = schemas
            return _command()
        if name == "timezone":
            try:
                from zoneinfo import ZoneInfo
                ZoneInfo(str(ast.value))
            except Exception:
                raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, f'invalid timezone "{ast.value}"') from None
            session.timezone = str(ast.value)
            return _command()
        if name == "statement_timeout":
            if isinstance(ast.value, bool) or not isinstance(ast.value, int) or ast.value < 0:
                raise SqlError(sql_errors.INVALID_PARAMETER_VALUE, "statement_timeout must be a non-negative integer")
            session.statement_timeout_ms = ast.value
            return _command()
        raise SqlError(sql_errors.UNDEFINED_OBJECT, f'unrecognized configuration parameter "{name}"')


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
