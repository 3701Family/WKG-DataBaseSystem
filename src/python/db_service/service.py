"""DatabaseService lifecycle: engine, catalog, dispatcher and HTTP server."""

from __future__ import annotations

import logging
import base64
import threading
from typing import Any

from db_service.catalog.bootstrap import CatalogBootstrap
from db_service.config import Config
from db_service.dispatch.dispatcher import Dispatcher
from db_service.dispatch.dispatcher_v2 import DispatcherV2
from db_service.dispatch.execution_gate import ExecutionGate
from db_service.dispatch.transaction_manager import TransactionManager
from db_service.http.server import HttpApiServer
from db_service.service_state import Phase, ServiceState
from db_service.session.manager import SessionManager
from db_service.session.tx_state import TxState
from db_service.sql.executor import SqlExecutor
from db_service.storage.engine_gateway import EngineGateway
from db_service.security.auth import ensure_bootstrap_admin
from db_service.security.column_crypto import ColumnKeyProvider

_logger = logging.getLogger("db_service.service")


class DatabaseService:
    """Owns the logical database service and all of its in-memory state."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.state = ServiceState()
        self.sessions = SessionManager()
        self.gate = ExecutionGate()
        self.gateway: EngineGateway | None = None
        self.catalog: Any | None = None
        self.executor: SqlExecutor | None = None
        self.tx_manager: TransactionManager | None = None
        self.dispatcher: Dispatcher | None = None
        self.legacy_dispatcher: Dispatcher | None = None
        self.column_keys: ColumnKeyProvider | None = None
        self.recovery_status: str | None = None
        self.http_server: HttpApiServer | None = None
        self._lifecycle_lock = threading.RLock()
        self._stopped = False

    # -- startup -------------------------------------------------------
    def start(self) -> None:
        with self._lifecycle_lock:
            if self.state.phase is not Phase.STARTING:
                raise RuntimeError("service has already been started")
            gateway: EngineGateway | None = None
            try:
                encryption_key: bytes | None = None
                if self.config.storage_encryption_key is not None:
                    try:
                        encryption_key = base64.b64decode(
                            self.config.storage_encryption_key.encode("ascii"),
                            validate=True,
                        )
                    except Exception:
                        raise RuntimeError(
                            "storage_encryption_key must be valid base64"
                        ) from None
                    if len(encryption_key) != 32:
                        raise RuntimeError(
                            "storage_encryption_key must decode to exactly 32 bytes"
                        )
                elif self.config.storage_encryption_required:
                    raise RuntimeError(
                        "storage_encryption_required is set but no storage_encryption_key was provided"
                    )
                gateway = EngineGateway.open(
                    str(self.config.data_dir),
                    on_fatal=self._on_gateway_fatal,
                    encryption_key=encryption_key,
                )
                self.gateway = gateway
                self.recovery_status = gateway.recovery_status
                if self.recovery_status not in ("clean", "recovered"):
                    raise RuntimeError(
                        f"unsupported Engine recovery status {self.recovery_status!r}"
                    )
                self.catalog = CatalogBootstrap(gateway).load()
                self.column_keys = ColumnKeyProvider.from_config(self.config.column_keys)
                ensure_bootstrap_admin(
                    self.catalog,
                    gateway,
                    self.config.bootstrap_admin_username,
                    self.config.bootstrap_admin_password,
                )
                self.executor = SqlExecutor(self.catalog, gateway)
                self.tx_manager = TransactionManager(
                    self.catalog, gateway, self.executor, self.column_keys
                )
                self.dispatcher = DispatcherV2(self)
                self.legacy_dispatcher = (
                    Dispatcher(self) if self.config.enable_v1_legacy else None
                )
                self.state.mark_ready()
            except BaseException:
                self.state.mark_failed("startup failed")
                if gateway is not None:
                    try:
                        gateway.close(swallow=True)
                    except Exception:
                        _logger.exception("failed to close engine after startup error")
                raise

    def start_http(self) -> str:
        with self._lifecycle_lock:
            if not self.state.is_ready or self.dispatcher is None:
                raise RuntimeError("service is not ready")
            if self.http_server is not None:
                return self.http_server.base_url
            server = HttpApiServer(
                self.config, self.dispatcher, self.state, self.legacy_dispatcher
            )
            server.start_background()
            self.http_server = server
            return server.base_url

    def capabilities_payload(self) -> dict[str, bool]:
        provider = self.column_keys
        engine_caps = set(EngineGateway.hotpath_capabilities())
        return {
            "alter_table": False,
            "sequences": True,
            "triggers": False,
            "functions": False,
            "auth": True,
            "privileges": True,
            "column_privileges": False,
            "system_catalog": False,
            "savepoints": True,
            "crash_recovery": "crash_recovery" in engine_caps,
            "column_encryption": bool(provider is not None and provider.enabled),
                    "storage_encryption": bool(
                        self.gateway is not None and self.gateway.is_encrypted
                    ),
            "backup": False,
        }

    # -- fatal handling ------------------------------------------------
    def _on_gateway_fatal(self, reason: str) -> None:
        if self.state.phase in (Phase.STOPPING, Phase.STOPPED):
            return
        self.handle_fatal(reason)

    def handle_fatal(self, reason: str) -> None:
        """Invalidate every session and make the service permanently unready."""

        self.state.mark_failed(reason)
        self.sessions.invalidate_all()
        self.gate.reset()

    # -- shutdown ------------------------------------------------------
    def stop(self) -> None:
        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True
            self.state.begin_stopping()
            server = self.http_server
            if server is not None:
                try:
                    server.stop(idle_timeout=30.0)
                except Exception:
                    _logger.exception("error while stopping HTTP server")
            failure = False
            if self.tx_manager is not None:
                for session in self.sessions.snapshot():
                    if session.tx_state is TxState.NONE:
                        continue
                    try:
                        self.tx_manager.rollback_session(session)
                    except Exception as exc:
                        failure = True
                        _logger.error(
                            "failed to roll back session during shutdown: %s",
                            exc,
                            exc_info=(type(exc), exc, exc.__traceback__),
                        )
            self.sessions.invalidate_all()
            self.gate.reset()
            if self.gateway is not None:
                try:
                    self.gateway.close()
                except Exception as exc:
                    failure = True
                    _logger.error(
                        "failed to close storage engine cleanly: %s",
                        exc,
                        exc_info=(type(exc), exc, exc.__traceback__),
                    )
            if failure:
                self.state.mark_failed("shutdown failure")
            else:
                self.state.mark_stopped()
