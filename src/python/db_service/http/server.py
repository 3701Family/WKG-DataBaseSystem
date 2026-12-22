"""Threaded HTTP/1.1 server hosting the five JSON protocol routes."""

from __future__ import annotations

import logging
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from db_service.common.errors import AppError, ProtocolError
from db_service.http import request_parser, response_writer, router
from db_service.http.router import Route
from db_service.protocol import codes
from db_service.service_state import Phase

_logger = logging.getLogger("db_service.http")


class _DatabaseHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address,
        dispatcher: Any,
        config: Any,
        state: Any,
        legacy_dispatcher: Any | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.legacy_dispatcher = legacy_dispatcher
        self.config = config
        self.state = state
        self._active = 0
        self._active_condition = threading.Condition()
        super().__init__(address, _DatabaseRequestHandler)

    def begin_request(self) -> None:
        with self._active_condition:
            self._active += 1

    def end_request(self) -> None:
        with self._active_condition:
            self._active -= 1
            if self._active <= 0:
                self._active_condition.notify_all()

    def wait_idle(self, timeout: float | None = None) -> bool:
        with self._active_condition:
            return self._active_condition.wait_for(
                lambda: self._active == 0, timeout=timeout
            )


class _DatabaseRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WKG-DatabaseService/1.0"
    sys_version = ""
    timeout = 60

    # Every HTTP method reaches the same router; unknown methods then become
    # protocol 405 responses for known paths instead of http.server's HTML 501.
    def __getattr__(self, name: str):
        if name.startswith("do_"):
            return self._handle_request
        raise AttributeError(name)

    def log_message(self, format: str, *args: Any) -> None:
        _logger.debug("%s - %s", self.address_string(), format % args)

    def handle_one_request(self) -> None:
        # A peer may reset an idle keep-alive connection (or vanish before the
        # request line is complete).  That is an ordinary transport event, not
        # an internal service failure, and must not make /health fail.
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def finish(self) -> None:
        try:
            super().finish()
        except (ConnectionError, TimeoutError):
            pass

    def _handle_request(self) -> None:
        server: _DatabaseHTTPServer = self.server  # type: ignore[assignment]
        dispatcher = server.dispatcher
        server.begin_request()
        self._route_session_id: str | None = None
        self._body_consumed = False
        try:
            try:
                route = router.resolve_route(
                    self.command, self.path, enable_v1=bool(getattr(server.config, "enable_v1_legacy", False))
                )
                dispatcher = (
                    server.dispatcher
                    if route.version == 2 or server.legacy_dispatcher is None
                    else server.legacy_dispatcher
                )
                self._dispatcher = dispatcher
                if (
                    server.state.phase is Phase.STOPPING
                    and route.name != "health"
                ):
                    raise AppError(
                        code=codes.SERVICE_UNAVAILABLE,
                        message="Service is stopping",
                        http_status=503,
                        tx_state=None,
                    )
                self._route_session_id = route.session_id
                if route.name == "health":
                    self._discard_optional_body()
                    result = dispatcher.health()
                    response_writer.write_json(self, 200, result)
                elif route.name == "create_session":
                    body = self._read_json_body()
                    result = dispatcher.create_session(body)
                    response_writer.write_json(self, 201, result)
                elif route.name == "delete_session":
                    self._discard_optional_body()
                    dispatcher.delete_session(route.session_id or "")
                    response_writer.write_no_content(self)
                elif route.name == "execute":
                    body = self._read_json_body()
                    result = dispatcher.execute(
                        route.session_id or "", body
                    )
                    response_writer.write_json(self, 200, result)
                elif route.name == "script":
                    body = self._read_json_body()
                    result = dispatcher.script(route.session_id or "", body)
                    response_writer.write_json(self, 200, result)
                else:  # pragma: no cover - route table and dispatcher are in sync
                    raise AppError(
                        code=codes.ROUTE_NOT_FOUND,
                        message="Route not found",
                        http_status=404,
                        tx_state=None,
                    )
            except AppError as exc:
                if exc.http_status in (413, 415):
                    self.close_connection = True
                if exc.tx_state is None and self._route_session_id is not None:
                    exc.tx_state = dispatcher.sessions.peek_tx_state(
                        self._route_session_id
                    )
                self._write_error(exc)
            except ProtocolError as exc:
                # A malformed JSON body or header is a request-shape failure;
                # it never changes a session's transaction state.
                self.close_connection = True
                error = dispatcher.invalid_request(
                    exc.message, self._route_session_id
                )
                self._write_error(error)
            except (ConnectionError, TimeoutError):
                self.close_connection = True
            except Exception as exc:  # never leak a traceback to the client
                error = dispatcher.internal_error(exc)
                self._write_error(error)
        finally:
            server.end_request()

    def _write_error(self, error: AppError) -> None:
        try:
            response_writer.write_json(
                self, error.http_status, error.error_body(), error.headers
            )
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _read_json_body(self) -> dict:
        headers = self.headers
        chunked = request_parser.is_chunked(headers)
        length = request_parser.declared_length(headers)
        if chunked and length is not None:
            self.close_connection = True
            raise ProtocolError(
                "request must not send both Transfer-Encoding and Content-Length"
            )
        has_body = chunked or (length is not None and length > 0)
        if has_body:
            try:
                request_parser.require_json_media_type(headers)
            except AppError:
                self.close_connection = True
                raise
        try:
            body = request_parser.read_request_body(
                self.rfile, headers, self.server.config.max_request_bytes
            )
        except AppError:
            self.close_connection = True
            raise
        self._body_consumed = True
        if not body:
            return {}
        return request_parser.parse_json_object(body)

    def _discard_optional_body(self) -> None:
        headers = self.headers
        chunked = request_parser.is_chunked(headers)
        length = request_parser.declared_length(headers)
        if chunked or (length is not None and length > 0):
            try:
                request_parser.read_request_body(
                    self.rfile, headers, self.server.config.max_request_bytes
                )
            except AppError:
                self.close_connection = True
                raise
            self._body_consumed = True


class HttpApiServer:
    """Lifecycle wrapper around the threaded HTTP server."""

    def __init__(self, config: Any, dispatcher: Any, state: Any, legacy_dispatcher: Any | None = None) -> None:
        self.config = config
        self._server = _DatabaseHTTPServer(
            (config.host, config.port), dispatcher, config, state, legacy_dispatcher
        )
        self._scheme = "http"
        if getattr(config, "tls_cert_file", None) and getattr(config, "tls_key_file", None):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(config.tls_cert_file, config.tls_key_file)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
            self._scheme = "https"
        self._thread: threading.Thread | None = None
        self._stopped = False

    @property
    def host(self) -> str:
        return str(self._server.server_address[0])

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"{self._scheme}://{self.host}:{self.port}"

    def start_background(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="db-service-http",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, idle_timeout: float = 30.0) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._thread is not None:
            self._server.shutdown()
            self._server.wait_idle(idle_timeout)
            self._server.server_close()
            self._thread.join(timeout=5.0)
        else:
            self._server.server_close()
