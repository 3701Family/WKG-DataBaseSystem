from __future__ import annotations

import io
import socket

from db_cli.__main__ import build_parser, main
from db_cli.client import QueryClient
from db_cli.repl import WkgShell


def test_cli_default_port_is_12224():
    assert build_parser().parse_args([]).port == 12224
    assert QueryClient().port == 12224


def _run_cli(host, port, text, *extra_args):
    out = io.StringIO()
    err = io.StringIO()
    code = main(
        ["--host", host, "--port", str(port), *extra_args],
        stdin=io.StringIO(text),
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_cli_pipe_queries_meta_commands_and_cleanup(live_service):
    service, host, port = live_service
    text = (
        "CREATE TABLE cli_t (id INT PRIMARY KEY, name TEXT);\n"
        "INSERT INTO cli_t VALUES (1, '张三'), (2, NULL);\n"
        "SELECT id, name FROM cli_t ORDER BY id;\n"
        "\\conninfo\n"
        "\\?\n"
        "\\q\n"
        "SELECT 'not-executed';\n"
    )
    code, out, err = _run_cli(host, port, text)
    assert code == 0, err
    assert err == ""
    assert "CREATE TABLE" in out
    assert "INSERT 0 2" in out
    assert "张三" in out
    assert "NULL" in out
    assert "(2 rows)" in out
    assert "session_id:" in out and "tx_state:" in out
    assert "Meta commands:" in out
    assert "not-executed" not in out
    assert service.sessions.count() == 0


def test_cli_command_option_runs_multiple_statements_and_cleans_up(live_service):
    service, host, port = live_service
    code, out, err = _run_cli(
        host,
        port,
        "",
        "--command",
        "CREATE TABLE one (id INT); INSERT INTO one VALUES (7); SELECT id FROM one;",
    )
    assert code == 0, err
    assert "INSERT 0 1" in out and "(1 row)" in out and "7" in out
    assert service.sessions.count() == 0
    code, out, err = _run_cli(host, port, "", "-c", "SELECT 42 AS answer")
    assert code == 0
    assert "answer" in out and "42" in out and "(1 row)" in out


def test_cli_noninteractive_error_stops_and_returns_nonzero(live_service):
    service, host, port = live_service
    text = (
        "CREATE TABLE dup (id INT PRIMARY KEY);\n"
        "INSERT INTO dup VALUES (1);\n"
        "INSERT INTO dup VALUES (1);\n"
        "SELECT 'must-not-run';\n"
    )
    code, out, err = _run_cli(host, port, text)
    assert code == 1
    assert "SQLSTATE: 23505" in err
    assert "duplicate key" in err
    assert "must-not-run" not in out
    assert service.sessions.count() == 0
    client = QueryClient(host, port)
    sid = client.create_session("verify")
    try:
        result = client.execute(sid, "SELECT count(*) FROM dup")
        assert result["rows"] == [[1]]
    finally:
        client.delete_session(sid)


def test_cli_interactive_prompts_reflect_transaction_state(live_service):
    service, host, port = live_service
    client = QueryClient(host, port)
    out = io.StringIO()
    err = io.StringIO()
    shell = WkgShell(
        client,
        out=out,
        err=err,
        interactive=True,
        show_banner=False,
    )
    stdin = io.StringIO(
        "CREATE TABLE tx_t (id INT PRIMARY KEY);\n"
        "START TRANSACTION;\n"
        "INSERT INTO tx_t VALUES (1);\n"
        "SELEC broken;\n"
        "SELECT 1;\n"
        "ROLLBACK;\n"
        "\\q\n"
    )
    code = shell.run(stdin=stdin)
    text = out.getvalue()
    errors = err.getvalue()
    assert code == 0, errors
    assert "wkg=> " in text
    assert "wkg=*> " in text
    assert "wkg=!> " in text
    assert "SQLSTATE: 42601" in errors
    assert "SQLSTATE: 25P02" in errors
    assert "ROLLBACK" in text
    assert service.sessions.count() == 0


def test_cli_connection_refused_reports_error():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    code, out, err = _run_cli("127.0.0.1", port, "", "-c", "SELECT 1")
    assert code == 1
    assert "ERROR:  cannot connect to database service" in err
    assert out == ""
