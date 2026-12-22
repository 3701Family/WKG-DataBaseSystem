"""Command-line entry point: ``python -m db_service``."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading

if __package__ in (None, ""):  # allow ``python src/python/db_service/__main__.py``
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db_service.common.logging import configure_logging
from db_service.config import Config
from db_service.service import DatabaseService

_logger = logging.getLogger("db_service")


def _default_data_dir(default: str) -> str:
    """Keep packaged mutable data outside the PyInstaller bundle."""

    if not getattr(sys, "frozen", False):
        return default
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return os.path.join(local_app_data, "WKG-DataBaseSystem", "data")
    return os.path.join(os.path.expanduser("~"), ".wkg-database", "data")


def _install_console_stop_handler(stop_event: threading.Event, done_event: threading.Event):
    """Turn Windows console close/logoff into the graceful stop_event path."""

    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def handler(event_code: int) -> bool:
            stop_event.set()
            if event_code in (2, 5, 6):  # CLOSE, LOGOFF, SHUTDOWN
                done_event.wait(4.5)
            return True

        callback = handler_type(handler)
        kernel32 = ctypes.windll.kernel32
        if not kernel32.SetConsoleCtrlHandler(callback, True):
            return None

        def cleanup() -> None:
            try:
                kernel32.SetConsoleCtrlHandler(callback, False)
            except Exception:
                pass

        return cleanup
    except Exception:  # pragma: no cover - console handler is best effort
        return None


def _build_parser() -> argparse.ArgumentParser:
    defaults = Config()
    parser = argparse.ArgumentParser(
        prog="python -m db_service",
        description="WKG database HTTP/JSON service",
    )
    parser.add_argument("--host", default=defaults.host, help="listen host")
    parser.add_argument("--port", type=int, default=defaults.port, help="listen port")
    parser.add_argument(
        "--data-dir",
        default=_default_data_dir(str(defaults.data_dir)),
        help="database data directory (created on first start)",
    )
    parser.add_argument(
        "--max-request-bytes",
        type=int,
        default=defaults.max_request_bytes,
        help="maximum HTTP request body size in bytes",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=defaults.max_rows,
        help="maximum allowed max_rows value",
    )
    parser.add_argument(
        "--default-max-rows",
        type=int,
        default=defaults.default_max_rows,
        help="default max_rows value",
    )
    parser.add_argument(
        "--log-level",
        default=defaults.log_level,
        help="logging level (DEBUG, INFO, WARNING, ERROR)",
    )
    parser.add_argument(
        "--bootstrap-admin",
        default=os.environ.get("WKGDB_BOOTSTRAP_ADMIN"),
        help="initial administrator username (or WKGDB_BOOTSTRAP_ADMIN)",
    )
    parser.add_argument(
        "--bootstrap-admin-password",
        default=os.environ.get("WKGDB_BOOTSTRAP_ADMIN_PASSWORD"),
        help="initial administrator password (or WKGDB_BOOTSTRAP_ADMIN_PASSWORD)",
    )
    parser.add_argument(
        "--enable-v1-legacy",
        action="store_true",
        help="enable the unauthenticated /api/v1 compatibility routes",
    )
    parser.add_argument("--tls-cert-file", default=defaults.tls_cert_file)
    parser.add_argument("--tls-key-file", default=defaults.tls_key_file)
    parser.add_argument(
        "--column-key",
        action="append",
        default=[],
        metavar="NAME=BASE64",
        help="configure a 32-byte base64 column-encryption key (repeatable)",
    )
    parser.add_argument(
        "--storage-encryption-key",
        default=os.environ.get("WKGDB_STORAGE_ENCRYPTION_KEY"),
        help="base64 32-byte Engine storage encryption key (or WKGDB_STORAGE_ENCRYPTION_KEY)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        column_keys: dict[str, str] = {}
        for entry in args.column_key:
            if "=" not in entry:
                raise ValueError("--column-key must be NAME=BASE64")
            name, value = entry.split("=", 1)
            if not name or not value:
                raise ValueError("--column-key must be NAME=BASE64")
            column_keys[name] = value
        config = Config(
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            max_request_bytes=args.max_request_bytes,
            max_rows=args.max_rows,
            default_max_rows=args.default_max_rows,
            log_level=args.log_level,
            bootstrap_admin_username=args.bootstrap_admin,
            bootstrap_admin_password=args.bootstrap_admin_password,
            enable_v1_legacy=args.enable_v1_legacy,
            tls_cert_file=args.tls_cert_file,
            tls_key_file=args.tls_key_file,
            column_keys=column_keys,
            storage_encryption_key=args.storage_encryption_key,
        )
    except ValueError as exc:
        print(f"invalid configuration: {exc}", file=sys.stderr)
        return 2
    configure_logging(config.log_level)
    service = DatabaseService(config)
    try:
        service.start()
    except Exception as exc:
        _logger.error("database service failed to start: %s", exc)
        return 1
    try:
        base_url = service.start_http()
    except Exception as exc:
        _logger.error("failed to start HTTP server: %s", exc)
        service.stop()
        return 1
    _logger.info("database service listening at %s/api/v2", base_url)

    stop_event = threading.Event()
    shutdown_done = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        stop_event.set()

    uninstall_console_handler = _install_console_stop_handler(
        stop_event, shutdown_done
    )
    try:
        signal.signal(signal.SIGINT, request_stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, request_stop)
    except (ValueError, OSError):  # pragma: no cover - non-main-thread invocation
        pass
    try:
        while not stop_event.wait(0.5):
            thread = service.http_server._thread if service.http_server else None
            if thread is not None and not thread.is_alive():
                _logger.error("HTTP server thread stopped unexpectedly")
                break
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
        shutdown_done.set()
        if uninstall_console_handler is not None:
            uninstall_console_handler()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
