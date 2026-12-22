from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from db_service.catalog.bootstrap import CatalogBootstrap
from db_service.common.errors import SqlError
from db_service.result.encoder import encode_result
from db_service.sql.executor import SqlExecutor
from db_service.sql.lexer import tokenize
from db_service.sql.parser import parse_statement
from db_service.storage.engine_gateway import EngineGateway


class Env:
    def __init__(self, path: str) -> None:
        self.gateway = EngineGateway.open(path)
        self.catalog = CatalogBootstrap(self.gateway).load()
        self.executor = SqlExecutor(self.catalog, self.gateway)

    def close(self) -> None:
        if self.gateway.in_transaction:
            self.gateway.rollback()
        self.gateway.close()

    def execute(self, sql: str, params: list | None = None, *, max_rows: int = 100):
        ast = parse_statement(tokenize(sql))
        self.gateway.begin()
        try:
            result = self.executor.execute(ast, params or [])
            self.gateway.commit()
        except BaseException:
            if self.gateway.in_transaction:
                self.gateway.rollback()
                self.gateway.invalidate_handles()
            raise
        return encode_result(result, max_rows=max_rows)


@pytest.fixture
def env(db_dir):
    environment = Env(os.path.join(db_dir, "data"))
    try:
        yield environment
    finally:
        environment.close()


def rows_of(encoded):
    return encoded["rows"]


def test_create_table_dml_and_select(env):
    env.execute(
        "CREATE TABLE items (id INT PRIMARY KEY, name VARCHAR(10) NOT NULL UNIQUE, "
        "price NUMERIC(8,2) DEFAULT 0 CHECK (price >= 0))"
    )
    env.execute("CREATE INDEX idx_price ON items (price)")
    result = env.execute(
        "INSERT INTO items (id, name, price) VALUES (1, 'a', 1.5), (2, 'b', 2.25) "
        "RETURNING id, name"
    )
    assert result["kind"] == "rows"
    assert result["affected_rows"] == 2
    assert rows_of(result) == [[1, "a"], [2, "b"]]
    result = env.execute("SELECT * FROM items ORDER BY id DESC")
    assert rows_of(result) == [[2, "b", "2.25"], [1, "a", "1.50"]]
    assert env.execute("SELECT count(*) AS n FROM items")["rows"] == [[2]]
    update = env.execute(
        "UPDATE items SET price = price + 1 WHERE id = $1 RETURNING id, price", [1]
    )
    assert rows_of(update) == [[1, "2.50"]]
    assert rows_of(env.execute("SELECT price FROM items WHERE price >= 2 ORDER BY price")) == [
        ["2.25"],
        ["2.50"],
    ]
    delete = env.execute("DELETE FROM items WHERE id = 2 RETURNING id")
    assert rows_of(delete) == [[2]]
    assert rows_of(env.execute("SELECT id FROM items")) == [[1]]


def test_constraints_and_sqlstates(env):
    env.execute(
        "CREATE TABLE t (id INT PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
        "n INT CHECK (n > 0))"
    )
    env.execute("INSERT INTO t VALUES (1, 'a', 1)")
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO t VALUES (1, 'b', 1)")
    assert exc.value.sqlstate == "23505"
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO t VALUES (2, NULL, 1)")
    assert exc.value.sqlstate == "23502"
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO t VALUES (2, 'b', 0)")
    assert exc.value.sqlstate == "23514"
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO t VALUES (2, 'a', 1)")
    assert exc.value.sqlstate == "23505"
    assert env.execute("SELECT count(*) FROM t")["rows"] == [[1]]


def test_foreign_keys(env):
    env.execute("CREATE TABLE parent (id INT PRIMARY KEY)")
    env.execute(
        "CREATE TABLE child (id INT PRIMARY KEY, pid INT REFERENCES parent(id))"
    )
    env.execute("INSERT INTO parent VALUES (1), (2)")
    env.execute("INSERT INTO child VALUES (1, 1), (2, NULL)")
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO child VALUES (3, 99)")
    assert exc.value.sqlstate == "23503"
    with pytest.raises(SqlError) as exc:
        env.execute("DELETE FROM parent WHERE id = 1")
    assert exc.value.sqlstate == "23503"
    env.execute("DELETE FROM child WHERE pid = 1")
    env.execute("DELETE FROM parent WHERE id = 1")
    # No child row references parent 2, so updating the parent key is allowed.
    env.execute("UPDATE parent SET id = 3 WHERE id = 2")
    assert rows_of(env.execute("SELECT id FROM parent")) == [[3]]
    env.execute("INSERT INTO child VALUES (3, 3)")
    with pytest.raises(SqlError) as exc:
        env.execute("UPDATE parent SET id = 4 WHERE id = 3")
    assert exc.value.sqlstate == "23503"


def test_transaction_rollback_physical_and_catalog(env):
    env.execute("CREATE TABLE t (id INT PRIMARY KEY)")
    env.execute("INSERT INTO t VALUES (1)")
    env.gateway.begin()
    env.executor.execute(parse_statement(tokenize("INSERT INTO t VALUES (2)")))
    env.executor.execute(
        parse_statement(tokenize("CREATE TABLE gone (id INT PRIMARY KEY)"))
    )
    env.executor.execute(
        parse_statement(tokenize("CREATE INDEX idx_extra ON t (id)"))
    )
    env.gateway.rollback()
    env.gateway.invalidate_handles()
    env.catalog.replace(CatalogBootstrap(env.gateway).load())
    assert env.execute("SELECT id FROM t")["rows"] == [[1]]
    assert "gone" not in env.catalog.tables
    assert "idx_extra" not in env.catalog.indexes
    env.execute("INSERT INTO t VALUES (2)")
    assert env.execute("SELECT id FROM t ORDER BY id")["rows"] == [[1], [2]]


def test_select_features(env):
    env.execute(
        "CREATE TABLE s (id INT PRIMARY KEY, grp TEXT, val INT, note TEXT)"
    )
    env.execute(
        "INSERT INTO s VALUES (1, 'a', 10, NULL), (2, 'a', 20, 'x'), "
        "(3, 'b', 5, 'y'), (4, 'b', NULL, 'z')"
    )
    env.execute("CREATE TABLE u (id INT PRIMARY KEY, sid INT, label TEXT)")
    env.execute("INSERT INTO u VALUES (1, 1, 'one'), (2, 1, 'uno'), (3, 3, 'three')")

    result = env.execute(
        "SELECT grp, count(*) AS n, sum(val) AS total, avg(val) AS av, min(val) AS lo, max(val) AS hi "
        "FROM s GROUP BY grp HAVING count(*) >= 2 ORDER BY grp"
    )
    assert rows_of(result) == [
        ["a", 2, 30, "15", 10, 20],
        ["b", 2, 5, "5", 5, 5],
    ]
    left = env.execute(
        "SELECT s.id, u.label FROM s LEFT JOIN u ON s.id = u.sid ORDER BY s.id, u.id"
    )
    assert rows_of(left) == [
        [1, "one"],
        [1, "uno"],
        [2, None],
        [3, "three"],
        [4, None],
    ]
    inner = env.execute(
        "SELECT s.id, u.label FROM s JOIN u ON s.id = u.sid WHERE u.label LIKE 't%'"
    )
    assert rows_of(inner) == [[3, "three"]]
    sub = env.execute(
        "SELECT id FROM s WHERE id IN (SELECT sid FROM u) ORDER BY id"
    )
    assert rows_of(sub) == [[1], [3]]
    scalar = env.execute("SELECT id, (SELECT count(*) FROM u WHERE u.sid = s.id) AS c FROM s ORDER BY id")
    assert rows_of(scalar) == [[1, 2], [2, 0], [3, 1], [4, 0]]
    distinct = env.execute("SELECT DISTINCT grp FROM s ORDER BY grp")
    assert rows_of(distinct) == [["a"], ["b"]]
    nulls = env.execute("SELECT val FROM s ORDER BY val DESC NULLS FIRST")
    assert rows_of(nulls) == [[None], [20], [10], [5]]
    between = env.execute(
        "SELECT id FROM s WHERE val BETWEEN 5 AND 20 ORDER BY id"
    )
    assert rows_of(between) == [[1], [2], [3]]
    case_ins = env.execute("SELECT id FROM s WHERE note IS NULL")
    assert rows_of(case_ins) == [[1]]


def test_views_are_read_only_and_expand(env):
    env.execute("CREATE TABLE t (id INT PRIMARY KEY, label TEXT)")
    env.execute("INSERT INTO t VALUES (1, 'a'), (2, 'b')")
    env.execute("CREATE VIEW v AS SELECT id AS key, label FROM t WHERE id > 1")
    assert rows_of(env.execute("SELECT * FROM v")) == [[2, "b"]]
    assert rows_of(env.execute("SELECT count(*) FROM v")) == [[1]]
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO v VALUES (3, 'c')")
    assert exc.value.sqlstate == "0A000"
    env.execute("DROP VIEW v")
    assert "v" not in env.catalog.views


def test_parameter_types_and_roundtrip(env):
    env.execute(
        "CREATE TABLE p (id INT PRIMARY KEY, b BOOL, n NUMERIC(10,2), t TEXT, "
        "d DATE, ts TIMESTAMP WITH TIME ZONE, ntz TIMESTAMP WITHOUT TIME ZONE, raw BYTEA)"
    )
    env.execute(
        "INSERT INTO p VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        [
            1,
            True,
            "95.50",
            "张三",
            "2026-12-22",
            "2026-12-22T11:42:27.123456+08:00",
            "2026-12-22T11:42:27.123456",
            "AQID",
        ],
    )
    result = env.execute("SELECT * FROM p")
    assert rows_of(result) == [
        [1, True, "95.50", "张三", "2026-12-22", "2026-12-22T03:42:27.123456Z",
         "2026-12-22T11:42:27.123456", "AQID"]
    ]
    # SQL literals and casts also round-trip.
    env.execute(
        "INSERT INTO p (id, d, ts, ntz, n, b) VALUES "
        "(2, DATE '2026-01-02', TIMESTAMPTZ '2026-01-02T03:04:05Z', "
        "TIMESTAMP '2026-01-02T03:04:05', '7.25', true)"
    )
    assert env.execute("SELECT d, ts, ntz FROM p WHERE id=2")["rows"] == [
        ["2026-01-02", "2026-01-02T03:04:05Z", "2026-01-02T03:04:05"]
    ]
    # A decimal integer string is valid in an INT comparison context.
    assert env.execute("SELECT id FROM p WHERE id = $1", ["42"])["rows"] == []
    assert env.execute("SELECT id FROM p WHERE id = $1", ["2"])["rows"] == [[2]]
    env.execute("SELECT $1::INT AS x, $2::NUMERIC AS y", ["42", "1.25"])
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT $1::NUMERIC", [12])
    assert exc.value.sqlstate == "42804"
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT $1::BYTEA", ["!!!"])
    assert exc.value.sqlstate == "22P02"


def test_params_count_and_reuse(env):
    assert rows_of(env.execute("SELECT $1 + $1 AS x", [21])) == [[42]]
    assert rows_of(env.execute("SELECT $2::INT AS x", [None, 5])) == [[5]]
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT $1::INT", [])
    assert exc.value.sqlstate == "08P01"
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT $3::INT", [1, 2])
    assert exc.value.sqlstate == "08P01"
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT $0::INT", [1])
    assert exc.value.sqlstate == "42P02"
    assert rows_of(env.execute("SELECT '$1' AS s, \"$2\" FROM (SELECT 1 AS \"$2\") q")) == [
        ["$1", 1]
    ]


def test_max_rows_and_decimal_int_encoding(env):
    env.execute("CREATE TABLE nums (v BIGINT, d NUMERIC)")
    env.execute("INSERT INTO nums VALUES (9007199254740992, 1.50), (-9007199254740992, -0.250)")
    result = env.execute("SELECT v, d FROM nums ORDER BY v", max_rows=0)
    assert result["rows"] == []
    assert result["truncated"] is True
    assert [c["type_code"] for c in result["columns"]] == ["INT", "DECIMAL"]
    full = env.execute("SELECT v, d FROM nums ORDER BY v", max_rows=1)
    assert full["rows"] == [["-9007199254740992", "-0.250"]]
    assert full["truncated"] is True
    full2 = env.execute("SELECT v, d FROM nums ORDER BY v", max_rows=2)
    assert full2["rows"][1][0] == "9007199254740992"
    assert full2["truncated"] is False
