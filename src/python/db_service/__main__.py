"""Command-line entry point: ``python -m db_service``."""

from __future__ import annotations

import argparse
import logging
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
        default=str(defaults.data_dir),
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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        config = Config(
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            max_request_bytes=args.max_request_bytes,
            max_rows=args.max_rows,
            default_max_rows=args.default_max_rows,
            log_level=args.log_level,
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
    _logger.info("database service listening at %s/api/v1", base_url)

    stop_event = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        stop_event.set()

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
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
