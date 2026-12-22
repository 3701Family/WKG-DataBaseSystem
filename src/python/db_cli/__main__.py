"""Command-line entry point for the interactive WKG database client."""

from __future__ import annotations

import argparse
import os
import sys
from typing import TextIO

if __package__ in (None, ""):  # allow ``python src/python/db_cli/__main__.py``
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db_cli.client import QueryClient
from db_cli.repl import WkgShell


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wkgdb-cli",
        description="Interactive command-line client for the WKG HTTP/JSON database service",
    )
    parser.add_argument("--host", default="127.0.0.1", help="database service host")
    parser.add_argument("--port", type=int, default=12224, help="database service port")
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="max_rows sent with each statement (default: server default)",
    )
    parser.add_argument(
        "--client-name",
        default="wkgdb-cli",
        help="diagnostic client_name sent when creating the session",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="optional socket timeout in seconds (default: wait indefinitely)",
    )
    parser.add_argument(
        "-c",
        "--command",
        default=None,
        help="execute SQL text once and exit (statements are still split by ';')",
    )
    parser.add_argument(
        "--no-banner",
        action="store_true",
        help="do not print the interactive banner",
    )
    parser.add_argument("--username", default=os.environ.get("WKGDB_USERNAME"), help="v2 login username (or WKGDB_USERNAME)")
    parser.add_argument("--password", default=os.environ.get("WKGDB_PASSWORD"), help="v2 login password (or WKGDB_PASSWORD)")
    parser.add_argument(
        "--protocol",
        choices=("auto", "v1", "v2"),
        default="auto",
        help="auto uses v2 when --username is given, otherwise legacy v1",
    )
    parser.add_argument("--legacy-v1", action="store_true", help="force the legacy /api/v1 unauthenticated protocol")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    if not 1 <= args.port <= 65535:
        print("invalid port: must be between 1 and 65535", file=err)
        return 2
    if args.max_rows is not None and args.max_rows < 0:
        print("invalid max_rows: must not be negative", file=err)
        return 2
    if args.timeout is not None and args.timeout <= 0:
        print("invalid timeout: must be positive", file=err)
        return 2
    if args.legacy_v1:
        protocol_version = 1
    elif args.protocol == "v1":
        protocol_version = 1
    elif args.protocol == "v2" or args.username is not None:
        protocol_version = 2
    else:
        protocol_version = 1
    if protocol_version == 2 and (not args.username or args.password is None):
        print("v2 requires --username and --password (or WKGDB_USERNAME/WKGDB_PASSWORD)", file=err)
        return 2
    client = QueryClient(
        args.host,
        args.port,
        timeout=args.timeout,
        protocol_version=protocol_version,
        username=args.username,
        password=args.password,
    )
    shell = WkgShell(
        client,
        out=out,
        err=err,
        max_rows=args.max_rows,
        client_name=args.client_name,
        show_banner=not args.no_banner,
    )
    return shell.run(command=args.command, stdin=stdin if stdin is not None else sys.stdin)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
