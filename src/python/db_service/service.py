"""DatabaseService lifecycle: engine, catalog, dispatcher and HTTP server."""

from __future__ import annotations

import logging
import threading
from typing import Any

from db_service.catalog.bootstrap import CatalogBootstrap
from db_service.config import Config
from db_service.dispatch.dispatcher import Dispatcher
from db_service.dispatch.execution_gate import ExecutionGate
from db_service.dispatch.transaction_manager import TransactionManager
from db_service.http.server import HttpApiServer
from db_service.service_state import Phase, ServiceState
from db_service.session.manager import SessionManager
from db_service.session.tx_state import TxState
from db_service.sql.executor import SqlExecutor
from db_service.storage.engine_gateway import EngineGateway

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
                gateway = EngineGateway.open(
                    str(self.config.data_dir),
                    on_fatal=self._on_gateway_fatal,
                )
                self.gateway = gateway
                self.catalog = CatalogBootstrap(gateway).load()
                self.executor = SqlExecutor(self.catalog, gateway)
                self.tx_manager = TransactionManager(
                    self.catalog, gateway, self.executor
                )
                self.dispatcher = Dispatcher(self)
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
            server = HttpApiServer(self.config, self.dispatcher, self.state)
            server.start_background()
            self.http_server = server
            return server.base_url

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
