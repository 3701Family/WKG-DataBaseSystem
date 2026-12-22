from __future__ import annotations

import pytest

from db_service.common.errors import SqlError
from db_service.sql.lexer import split_statements, tokenize
from db_service.sql.nodes import (
    BinaryOp,
    Cast,
    CreateTableStmt,
    InsertStmt,
    OrderByItem,
    SelectStmt,
    TypedLiteral,
    TxStmt,
)
from db_service.sql.parser import parse_expression, parse_statement
from db_service.sql.type_system import TypeSpec, resolve_type_spec


def test_lexer_quotes_comments_and_params():
    tokens = tokenize("SELECT \"MiXeD\"\"x\", 'it''s', $1 -- $2\n, /* $3 /* nested */ */ $4")
    values = [(t.kind, t.value) for t in tokens]
    assert values == [
        ("WORD", "select"),
        ("WORD", 'MiXeD"x'),
        ("PUNCT", ","),
        ("STRING", "it's"),
        ("PUNCT", ","),
        ("PARAM", "1"),
        ("PUNCT", ","),
        ("PARAM", "4"),
    ]
    assert tokens[1].quoted
    assert tokens[0].value == "select"


def test_split_statements_ignores_empty_and_inner_semicolons():
    sql = " ; SELECT ';' AS x;; SELECT \"a;b\" FROM t; -- trailing ;\n /* ; */ ;"
    statements = split_statements(sql)
    assert len(statements) == 2
    assert parse_statement(statements[0]).items[0].alias == "x"
    assert parse_statement(statements[1]).items[0].expr.parts == ("a;b",)
    assert split_statements(";; -- x\n /* y */") == []


def test_lexer_errors():
    with pytest.raises(SqlError) as exc:
        tokenize("SELECT 'unterminated")
    assert exc.value.sqlstate == "42601"
    with pytest.raises(SqlError) as exc:
        tokenize("SELECT /* unterminated")
    assert exc.value.sqlstate == "42601"


def test_type_resolution():
    assert resolve_type_spec(TypeSpec("integer")).type_code == "INT"
    assert resolve_type_spec(TypeSpec("smallint")).int_bits == 16
    assert resolve_type_spec(TypeSpec("bigint")).int_bits == 64
    assert resolve_type_spec(TypeSpec("numeric", (10, 2))).precision == 10
    assert resolve_type_spec(TypeSpec("varchar", (20,))).length == 20
    assert resolve_type_spec(TypeSpec("timestamp")).code == "TIMESTAMP_NTZ"
    assert resolve_type_spec(TypeSpec("timestamp", with_time_zone=True)).code == "TIMESTAMP"
    assert resolve_type_spec(TypeSpec("timestamptz")).code == "TIMESTAMP"
    with pytest.raises(SqlError) as exc:
        resolve_type_spec(TypeSpec("jsonb"))
    assert exc.value.sqlstate == "0A000"
    with pytest.raises(SqlError) as exc:
        resolve_type_spec(TypeSpec("numeric", (39, 2)))
    assert exc.value.sqlstate == "22023"


def test_parse_ddl_and_dml():
    sql = """
    CREATE TABLE IF NOT EXISTS things (
        id BIGINT PRIMARY KEY,
        name VARCHAR(30) NOT NULL UNIQUE,
        amount NUMERIC(10,2) DEFAULT 0 CHECK (amount >= 0),
        status TEXT DEFAULT 'new',
        team_id INT REFERENCES teams(id) ON DELETE RESTRICT,
        CONSTRAINT uq_name_team UNIQUE (name, team_id),
        CHECK (id > 0)
    )
    """
    stmt = parse_statement(tokenize(sql))
    assert isinstance(stmt, CreateTableStmt)
    assert stmt.if_not_exists and stmt.name == "things"
    assert [c.name for c in stmt.columns] == ["id", "name", "amount", "status", "team_id"]
    assert stmt.columns[0].primary_key and stmt.columns[0].type_spec.name == "bigint"
    assert stmt.columns[1].not_null and stmt.columns[1].type_spec.modifiers == (30,)
    assert stmt.columns[2].default_sql == "0"
    assert stmt.columns[3].default_sql == "'new'"
    assert len(stmt.columns[2].constraints) == 1
    assert stmt.columns[4].constraints[0].ref_columns == ["id"]
    assert len(stmt.table_constraints) == 2

    insert = parse_statement(
        tokenize("INSERT INTO t (a, b) VALUES (1, 'x'), (2, DEFAULT) RETURNING a AS x, b")
    )
    assert isinstance(insert, InsertStmt)
    assert len(insert.rows) == 2 and insert.rows[1][1].__class__.__name__ == "DefaultExpr"
    assert insert.returning[0].alias == "x"
    update = parse_statement(
        tokenize("UPDATE t AS z SET a = a + 1, b = DEFAULT WHERE id = $1 RETURNING *")
    )
    assert update.alias == "z" and update.where.op == "="
    delete = parse_statement(tokenize("DELETE FROM t WHERE a IS NOT NULL"))
    assert delete.where.negated


def test_parse_select_features():
    sql = """
    SELECT DISTINCT a + 1 AS x, t.*, COUNT(*) AS n, 'a'::TEXT AS txt
    FROM t LEFT JOIN u ON t.id = u.tid
    WHERE a IN (1, 2) AND b BETWEEN 3 AND 4 OR NOT (c IS NULL)
    GROUP BY a HAVING COUNT(*) > 1
    ORDER BY x DESC NULLS LAST, n ASC
    LIMIT 10 OFFSET 2
    """
    stmt = parse_statement(tokenize(sql))
    assert isinstance(stmt, SelectStmt)
    assert stmt.distinct
    assert len(stmt.items) == 4
    assert stmt.items[1].star_qualifier == "t"
    assert stmt.items[2].expr.name == "count" and stmt.items[2].expr.star
    assert isinstance(stmt.items[0].expr, BinaryOp)
    assert isinstance(stmt.items[3].expr, Cast)
    assert stmt.from_items[0].kind == "left"
    assert isinstance(stmt.order_by[0], OrderByItem)
    assert stmt.order_by[0].descending and stmt.order_by[0].nulls_first is False
    assert stmt.limit.kind == "INT" and stmt.limit.value == "10"
    assert stmt.offset.kind == "INT"


def test_parse_expressions_and_transactions():
    expr = parse_expression(tokenize("DATE '2026-12-22' = '2026-12-22'::date"))
    assert isinstance(expr, BinaryOp)
    assert isinstance(expr.left, TypedLiteral)
    assert parse_statement(tokenize("start transaction")).kind == "begin"
    assert parse_statement(tokenize("BEGIN WORK")).kind == "begin"
    assert parse_statement(tokenize("commit")).kind == "commit"
    assert parse_statement(tokenize("rollback")).kind == "rollback"
    savepoint = parse_statement(tokenize("SAVEPOINT x"))
    assert savepoint.kind == "savepoint" and savepoint.name == "x"
    assert parse_statement(tokenize("ROLLBACK TO SAVEPOINT x")).kind == "rollback_to"
    assert parse_statement(tokenize("RELEASE SAVEPOINT x")).kind == "release"
    with pytest.raises(SqlError) as exc:
        parse_statement(tokenize("SELECT 1; SELECT 2"))
    assert exc.value.sqlstate == "42601"


def test_parse_errors():
    with pytest.raises(SqlError) as exc:
        parse_statement(tokenize("SELECT FROM"))
    assert exc.value.sqlstate == "42601"
    with pytest.raises(SqlError) as exc:
        parse_statement(tokenize("SELECT * FROM a RIGHT JOIN b ON a.id = b.id"))
    assert exc.value.sqlstate == "0A000"
    with pytest.raises(SqlError) as exc:
        parse_statement(tokenize("UPDATE t SET a = 1, WHERE id = 1"))
    assert exc.value.sqlstate == "42601"
