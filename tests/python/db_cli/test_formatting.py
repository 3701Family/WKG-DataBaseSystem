from __future__ import annotations

from db_cli.formatting import (
    command_tag,
    display_width,
    format_error,
    format_result,
    render_table,
)


def test_display_width_and_table_alignment():
    assert display_width("abc") == 3
    assert display_width("张三") == 4
    table = render_table(
        [{"name": "id"}, {"name": "name"}],
        [[1, "张三"], [2, None]],
    )
    lines = table.splitlines()
    assert lines[0].startswith("id")
    assert "name" in lines[0]
    assert "张三" in lines[2]
    assert "NULL" in lines[3]
    # Separator and every row line align by the widest display width.
    assert display_width(lines[0]) == display_width(lines[1])
    assert display_width(lines[2]) == display_width(lines[0])


def test_result_formatting_rows_command_and_truncation():
    rows = {
        "kind": "rows",
        "columns": [{"name": "id"}, {"name": "name"}],
        "rows": [[1, "a"], [2, None]],
        "affected_rows": None,
        "truncated": True,
    }
    text = format_result(rows, sql="SELECT * FROM t")
    assert "(2 rows)" in text
    assert "NULL" in text
    assert "truncated" in text
    command = format_result(
        {"kind": "command", "columns": [], "rows": [], "affected_rows": 3, "truncated": False},
        sql="INSERT INTO t VALUES (1),(2),(3)",
    )
    assert command.strip() == "INSERT 0 3"
    assert command_tag("UPDATE t SET a=1", 2) == "UPDATE 2"
    assert command_tag("DELETE FROM t", 0) == "DELETE 0"
    assert command_tag("START TRANSACTION", None) == "START TRANSACTION"
    assert command_tag("CREATE TABLE t (a INT)", None) == "CREATE TABLE"
    assert format_result(
        {"kind": "command", "columns": [], "rows": [], "affected_rows": None, "truncated": False},
        sql="DROP TABLE t",
    ).strip() == "DROP TABLE"
    returning = format_result(
        {"kind": "rows", "columns": [{"name": "id"}], "rows": [[1]], "affected_rows": 1, "truncated": False},
        sql="INSERT INTO t VALUES (1) RETURNING id",
    )
    assert "(1 row)" in returning
    assert "INSERT 0 1" in returning


def test_error_formatting_contains_stable_fields():
    text = format_error(
        {
            "code": "SQL_ERROR",
            "sqlstate": "23505",
            "message": "duplicate key",
            "tx_state": "aborted",
            "statement_index": 2,
        },
        status=400,
    )
    assert "ERROR:  duplicate key" in text
    assert "SQLSTATE: 23505" in text
    assert "CODE: SQL_ERROR" in text
    assert "TX_STATE: aborted" in text
    assert "STATEMENT_INDEX: 2" in text
    assert "HTTP_STATUS: 400" in text
