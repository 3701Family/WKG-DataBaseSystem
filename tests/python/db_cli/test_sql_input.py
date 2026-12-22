from __future__ import annotations

from db_cli.sql_input import SqlInputBuffer, split_complete_statements


def test_split_respects_strings_identifiers_and_comments():
    result = split_complete_statements(
        "SELECT ';' AS a, \"x;y\" FROM t; -- ; comment\n"
        "/* outer /* ; nested */ ; */ SELECT 2;"
    )
    assert len(result.statements) == 2
    assert result.statements[0].startswith("SELECT ';'")
    assert "SELECT 2;" in result.statements[1]
    assert result.remainder.strip() == ""
    assert not result.incomplete


def test_empty_statements_are_ignored_but_pending_sql_is_kept():
    split = split_complete_statements(" ; ; -- only comment\n/* ; */")
    assert split.statements == []
    assert not split.has_code and not split.incomplete
    buffer = SqlInputBuffer()
    assert buffer.feed(" ; ; -- only comment") == []
    assert buffer.feed("/* ; */") == []
    assert not buffer.pending

    split = split_complete_statements("SELECT 1")
    assert split.statements == []
    assert split.has_code and split.remainder.strip() == "SELECT 1"


def test_incomplete_quote_and_block_comment_are_detected():
    assert split_complete_statements("SELECT 'unterminated").incomplete
    assert split_complete_statements('SELECT "unterminated').incomplete
    assert split_complete_statements("SELECT 1; /* still open").incomplete
    # A line comment ends at its newline and is not incomplete.
    assert not split_complete_statements("-- comment\n").incomplete


def test_buffer_multiline_and_flush():
    buffer = SqlInputBuffer()
    assert buffer.feed("SELECT 1; SELECT '") == ["SELECT 1;"]
    assert buffer.pending
    assert buffer.feed(";' AS semi;") == ["SELECT '\n;' AS semi;"]
    assert not buffer.pending
    assert buffer.feed("SELECT 2") == []
    assert buffer.pending
    assert buffer.flush() == ["SELECT 2"]
    assert not buffer.pending
    assert buffer.flush() == []


def test_escaped_quotes_inside_literals():
    result = split_complete_statements("SELECT 'it''s; fine'; SELECT 2")
    assert len(result.statements) == 1
    assert result.statements[0].startswith("SELECT 'it''s; fine'")
    assert result.remainder.strip() == "SELECT 2"
