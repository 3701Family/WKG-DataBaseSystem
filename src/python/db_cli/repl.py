"""Interactive REPL and one-shot command runner for the WKG HTTP protocol."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TextIO

from db_cli.client import HttpError, QueryClient, ResponseError, TransportError
from db_cli.formatting import format_error, write_result
from db_cli.sql_input import SqlInputBuffer


class _Quit(Exception):
    pass


_HELP = """Meta commands:
  \\?          show this help
  \\conninfo   show connection and session information
  \\q          quit (rolls back open transaction and deletes the session)

SQL statements end with ';'. Multi-line input is supported and statements are
sent one at a time through /execute. Ctrl+C while entering a continuation
line clears the current input buffer.
"""


@dataclass
class WkgShell:
    client: QueryClient
    out: TextIO = sys.stdout
    err: TextIO = sys.stderr
    max_rows: int | None = None
    client_name: str = "wkgdb-cli"
    interactive: bool | None = None
    show_banner: bool = True
    session_id: str | None = None
    tx_state: str = "none"
    exit_code: int = 0
    _buffer: SqlInputBuffer | None = None
    _stop: bool = False
    _stop_on_error: bool = False

    def __post_init__(self) -> None:
        self._buffer = SqlInputBuffer()

    # -- lifecycle -----------------------------------------------------
    def run(
        self,
        *,
        command: str | None = None,
        stdin: TextIO | None = None,
    ) -> int:
        stream = stdin if stdin is not None else sys.stdin
        if self.interactive is None:
            self.interactive = bool(
                command is None and hasattr(stream, "isatty") and stream.isatty()
            )
        self._stop_on_error = not self.interactive
        if not self._connect():
            return self.exit_code or 1
        try:
            try:
                if command is not None:
                    self._run_text(command)
                else:
                    if self.interactive and self.show_banner:
                        self._write_banner()
                    self._read_loop(stream)
            except _Quit:
                pass
        finally:
            self._disconnect()
        return self.exit_code

    def _connect(self) -> bool:
        try:
            self.session_id = self.client.create_session(self.client_name)
        except HttpError as exc:
            self.err.write(format_error(exc.error, status=exc.status))
            self.err.write(
                "HINT:  make sure the database service is running and ready.\n"
            )
            self.err.flush()
            self.exit_code = 1
            return False
        except TransportError as exc:
            self.err.write(
                f"ERROR:  cannot connect to database service at "
                f"{self.client.base_url}: {exc}\n"
            )
            self.err.flush()
            self.exit_code = 1
            return False
        except ResponseError as exc:
            self.err.write(f"ERROR:  invalid response from server: {exc}\n")
            self.err.flush()
            self.exit_code = 1
            return False
        self.tx_state = "none"
        return True

    def _disconnect(self) -> None:
        if self.session_id is None:
            return
        session_id = self.session_id
        self.session_id = None
        try:
            self.client.delete_session(session_id)
        except HttpError as exc:
            if exc.status != 404:
                self.err.write(format_error(exc.error, status=exc.status))
                self.err.flush()
                self.exit_code = 1
        except TransportError as exc:
            self.err.write(
                f"WARNING:  could not delete the session: {exc}\n"
            )
            self.err.flush()
            if not self.interactive:
                self.exit_code = 1
        except ResponseError as exc:
            self.err.write(f"WARNING:  could not delete the session: {exc}\n")
            self.err.flush()

    def _write_banner(self) -> None:
        self.out.write(
            "WKG database CLI\n"
            f"Server: {self.client.base_url}/api/v1\n"
            f"Session: {self.session_id}\n"
            "Type \\? for help, \\q to quit.\n\n"
        )
        self.out.flush()

    # -- input ---------------------------------------------------------
    def _prompt(self) -> str:
        if self._buffer is not None and self._buffer.pending:
            return "wkg-> "
        if self.tx_state == "active":
            return "wkg=*> "
        if self.tx_state == "aborted":
            return "wkg=!> "
        if self.tx_state == "none":
            return "wkg=> "
        return "wkg=?> "

    def _read_loop(self, stream: TextIO) -> None:
        while not self._stop:
            if self.interactive:
                self.out.write(self._prompt())
                self.out.flush()
            try:
                line = stream.readline()
            except KeyboardInterrupt:
                if self._buffer is not None and self._buffer.pending:
                    self._buffer.clear()
                    self.err.write("^C  input buffer cleared\n")
                else:
                    self.err.write("\nUse \\q to quit.\n")
                self.err.flush()
                continue
            if line == "":
                break
            self._process_line(line.rstrip("\r\n"))
        if not self._stop and self._buffer is not None:
            for statement in self._buffer.flush():
                self._execute_statement(statement)
                if self._stop:
                    break

    def _run_text(self, text: str) -> None:
        for line in text.splitlines():
            self._process_line(line)
            if self._stop:
                return
        if not self._stop and self._buffer is not None:
            for statement in self._buffer.flush():
                self._execute_statement(statement)
                if self._stop:
                    break

    def _process_line(self, line: str) -> None:
        if self._stop:
            return
        if (
            self._buffer is not None
            and not self._buffer.pending
            and line.lstrip().startswith("\\")
        ):
            self._handle_meta(line.strip())
            return
        if self._buffer is None:
            return
        for statement in self._buffer.feed(line):
            if not self._execute_statement(statement) and self._stop:
                break

    # -- meta commands -------------------------------------------------
    def _handle_meta(self, line: str) -> None:
        command = line.split(None, 1)[0].lower() if line else ""
        if command in ("\\q", "\\quit"):
            raise _Quit()
        if command in ("\\?", "\\help"):
            self.out.write(_HELP + "\n")
            self.out.flush()
            return
        if command == "\\conninfo":
            self.out.write(
                f"server:      {self.client.base_url}/api/v1\n"
                f"session_id:  {self.session_id}\n"
                f"tx_state:    {self.tx_state}\n"
                f"max_rows:    "
                f"{self.max_rows if self.max_rows is not None else 'server default'}\n"
            )
            self.out.flush()
            return
        self.err.write(
            f"invalid command: {command}\nTry \\? for help.\n"
        )
        self.err.flush()

    # -- SQL execution -------------------------------------------------
    def _execute_statement(self, statement: str) -> bool:
        if self.session_id is None:
            self.err.write("ERROR:  no active session\n")
            self.err.flush()
            self.exit_code = 1
            self._stop = True
            return False
        try:
            result = self.client.execute(
                self.session_id, statement, max_rows=self.max_rows
            )
        except HttpError as exc:
            self.err.write(format_error(exc.error, status=exc.status))
            if exc.tx_state in ("none", "active", "aborted"):
                self.tx_state = exc.tx_state
            elif exc.status >= 500 or exc.code in (
                "INTERNAL_ERROR",
                "SESSION_NOT_FOUND",
            ):
                self.tx_state = "unknown"
            if exc.code == "INTERNAL_ERROR":
                self.err.write(
                    "WARNING:  the service invalidated all sessions after an "
                    "internal failure; do not assume the statement was rolled back.\n"
                )
            self.err.flush()
            return self._after_error()
        except TransportError as exc:
            self.err.write(
                f"ERROR:  connection failed: {exc}\n"
                "WARNING:  the SQL outcome is unknown; the CLI did not retry.\n"
            )
            self.err.flush()
            return self._after_error()
        except ResponseError as exc:
            self.err.write(f"ERROR:  invalid response from server: {exc}\n")
            self.err.flush()
            return self._after_error()
        except KeyboardInterrupt:
            self.err.write(
                "\nWARNING:  interrupted while waiting; the statement may still "
                "be executing on the server. The CLI did not automatically retry.\n"
            )
            self.err.flush()
            return self._after_error()
        state = result.get("tx_state")
        if isinstance(state, str):
            self.tx_state = state
        write_result(result, self.out, sql=statement)
        return True

    def _after_error(self) -> bool:
        if self._stop_on_error:
            self.exit_code = 1
            self._stop = True
            return False
        return True
