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


def test_table_level_constraints_and_column_defaults(env):
    env.execute(
        "CREATE TABLE parent (a INT, b INT, label TEXT, PRIMARY KEY (a, b))"
    )
    env.execute(
        "CREATE TABLE child (id INT PRIMARY KEY, pa INT, pb INT, "
        "created TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP, "
        "local_ts TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP, "
        "day DATE DEFAULT CURRENT_DATE, n INT DEFAULT 5 + 1, note VARCHAR(8), "
        "CONSTRAINT fk_child_parent FOREIGN KEY (pa, pb) REFERENCES parent (a, b), "
        "CONSTRAINT ck_child_n CHECK (n > 0))"
    )
    env.execute("INSERT INTO parent VALUES (1, 1, 'x')")
    row = env.execute(
        "INSERT INTO child (id, pa, pb) VALUES (1, 1, 1) "
        "RETURNING created, local_ts, day, n, note"
    )["rows"][0]
    assert row[0].endswith("Z") and "T" in row[0]
    assert "T" in row[1] and not row[1].endswith("Z")
    assert row[2] == date.today().isoformat()
    assert row[3] == 6 and row[4] is None
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO child (id, pa, pb, n) VALUES (2, 1, 1, 0)")
    assert exc.value.sqlstate == "23514"
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO child (id, pa, pb) VALUES (3, 1, 2)")
    assert exc.value.sqlstate == "23503"
    assert env.execute(
        "UPDATE child SET n = DEFAULT, note = 'ok' WHERE id = 1 RETURNING n, note"
    )["rows"] == [[6, "ok"]]
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO child (id, pa, pb, note) VALUES (4, 1, 1, 'toolongxx')")
    assert exc.value.sqlstate == "22001"


def test_composite_index_prefix_range_and_null_unique_semantics(env):
    env.execute("CREATE TABLE uq (a INT, b INT, c TEXT, UNIQUE (a, b))")
    env.execute("INSERT INTO uq VALUES (1, NULL, 'n1'), (1, NULL, 'n2'), (1, 2, 'x')")
    assert len(env.execute("SELECT * FROM uq")["rows"]) == 3
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO uq VALUES (1, 2, 'dup')")
    assert exc.value.sqlstate == "23505"
    env.execute("CREATE TABLE comp (a INT, b INT, c TEXT, PRIMARY KEY (a, b))")
    env.execute("CREATE INDEX idx_comp_c ON comp (c)")
    env.execute(
        "INSERT INTO comp VALUES (1, 10, 'x'), (1, 20, 'y'), (2, 10, 'z'), "
        "(2, 30, 'w'), (3, 40, 'n'), (5, 50, 'q')"
    )
    assert env.execute(
        "SELECT a, b FROM comp WHERE a > 1 AND a < 5 ORDER BY a, b"
    )["rows"] == [[2, 10], [2, 30], [3, 40]]
    assert env.execute(
        "SELECT a, b FROM comp WHERE a BETWEEN 2 AND 3 ORDER BY a, b"
    )["rows"] == [[2, 10], [2, 30], [3, 40]]
    assert env.execute(
        "SELECT a, b FROM comp WHERE a <= 2 AND b IN (10, 30) ORDER BY a, b"
    )["rows"] == [[1, 10], [2, 10], [2, 30]]
    assert env.execute(
        "SELECT a, b FROM comp WHERE b BETWEEN 10 AND 20 ORDER BY a, b"
    )["rows"] == [[1, 10], [1, 20], [2, 10]]
    env.execute("CREATE UNIQUE INDEX uq_c ON comp (c)")
    with pytest.raises(SqlError) as exc:
        env.execute("INSERT INTO comp VALUES (9, 90, 'x')")
    assert exc.value.sqlstate == "23505"
    assert env.execute("SELECT count(*) FROM comp")["rows"] == [[6]]
    env.execute("DROP INDEX uq_c")
    env.execute("INSERT INTO comp VALUES (6, 60, 'x')")
    with pytest.raises(SqlError) as exc:
        env.execute("CREATE UNIQUE INDEX uq_c ON comp (c)")
    assert exc.value.sqlstate == "23505"
    # No partial dictionary/catalog state after a failed unique index build.
    assert "uq_c" not in env.catalog.indexes
    assert env.execute("SELECT count(*) FROM comp")["rows"] == [[7]]


def test_advanced_expressions_grouping_and_temporal_input(env):
    env.execute("CREATE TABLE nums (id INT PRIMARY KEY, i INT, d NUMERIC(6,2), b BOOL, s TEXT)")
    env.execute(
        "INSERT INTO nums VALUES (1, 7, 1.50, true, 'Alpha'), "
        "(2, -7, 2.25, false, 'beta'), (3, NULL, NULL, NULL, NULL)"
    )
    assert env.execute("SELECT i / 2 AS q, i % 2 AS r FROM nums WHERE id = 2")["rows"] == [[-3, -1]]
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT 1 / 0")
    assert exc.value.sqlstate == "22012"
    with pytest.raises(SqlError) as exc:
        env.execute("SELECT 2147483647 + 1")
    assert exc.value.sqlstate == "22003"
    assert env.execute(
        "SELECT b IS TRUE AS t, b IS NOT FALSE AS nf, NOT b AS nb, "
        "b OR NULL AS o, b AND NULL AS a FROM nums ORDER BY id"
    )["rows"] == [
        [True, True, False, True, None],
        [False, False, True, None, False],
        [False, True, None, None, None],
    ]
    assert env.execute("SELECT id FROM nums WHERE NOT (i > 0) ORDER BY id")["rows"] == [[2]]
    assert env.execute("SELECT count(*), sum(i), avg(i), min(i), max(i) FROM nums WHERE false")["rows"] == [
        [0, None, None, None, None]
    ]
    assert env.execute(
        "SELECT s, count(*) AS n FROM nums GROUP BY s HAVING count(*) = 1 ORDER BY s NULLS FIRST"
    )["rows"] == [[None, 1], ["Alpha", 1], ["beta", 1]]
    assert env.execute(
        "SELECT s, count(*) AS n FROM nums GROUP BY s ORDER BY count(*) DESC, s NULLS LAST"
    )["rows"][-1] == [None, 1]
    assert env.execute(
        "SELECT i FROM nums ORDER BY i ASC"
    )["rows"] == [[-7], [7], [None]]
    assert env.execute(
        "SELECT i FROM nums ORDER BY i DESC"
    )["rows"] == [[None], [7], [-7]]
    assert env.execute(
        "SELECT id FROM nums ORDER BY id DESC LIMIT 1 OFFSET 1"
    )["rows"] == [[2]]
    assert env.execute("SELECT id FROM nums ORDER BY id LIMIT 0")["rows"] == []
    assert env.execute(
        "SELECT id FROM nums ORDER BY id LIMIT NULL OFFSET 1"
    )["rows"] == [[2], [3]]
    assert env.execute(
        "SELECT id FROM nums n WHERE EXISTS (SELECT 1 FROM nums n2 WHERE n2.id = n.id + 1) ORDER BY id"
    )["rows"] == [[1], [2]]
    assert env.execute(
        "SELECT id FROM nums n WHERE NOT EXISTS (SELECT 1 FROM nums n2 WHERE n2.id = n.id + 1) ORDER BY id"
    )["rows"] == [[3]]
    assert env.execute(
        "SELECT '2026-01-02 03:04:05'::TIMESTAMP AS ts, "
        "'2026-01-02 03:04:05+08:00'::TIMESTAMPTZ AS tstz"
    )["rows"] == [["2026-01-02T03:04:05", "2026-01-01T19:04:05Z"]]
    cast_row = env.execute(
        "SELECT TIMESTAMP '2026-01-02T03:04:05'::DATE AS d, "
        "CURRENT_DATE::TEXT AS ds, CURRENT_TIMESTAMP::TIMESTAMPTZ AS t"
    )["rows"][0]
    assert cast_row[0] == "2026-01-02"
    assert len(cast_row[1]) == 10
    assert cast_row[2].endswith("Z")


def test_reopen_preserves_metadata_rows_indexes_and_views(db_dir):
    path = os.path.join(db_dir, "data")
    first = Env(path)
    try:
        first.execute("CREATE TABLE p (id INT PRIMARY KEY, code TEXT UNIQUE, note TEXT DEFAULT 'n')")
        first.execute(
            "CREATE TABLE c (id INT PRIMARY KEY, pid INT REFERENCES p(id), "
            "x NUMERIC(5,2), CHECK (x IS NULL OR x >= 0))"
        )
        first.execute("CREATE INDEX idx_c_pid ON c (pid)")
        first.execute("CREATE VIEW v AS SELECT p.id, p.code, count(c.id) AS cnt "
                      "FROM p LEFT JOIN c ON p.id = c.pid GROUP BY p.id, p.code")
        first.execute("INSERT INTO p (id, code) VALUES (1, 'a'), (2, 'b')")
        first.execute("INSERT INTO c VALUES (1, 1, 1.25), (2, 1, 2.50), (3, 2, NULL)")
    finally:
        first.close()
    second = Env(path)
    try:
        assert sorted(second.catalog.tables) == ["c", "p"]
        assert "v" in second.catalog.views
        assert "idx_c_pid" in second.catalog.indexes
        assert second.execute("SELECT * FROM v ORDER BY id")["rows"] == [
            [1, "a", 2], [2, "b", 1]
        ]
        with pytest.raises(SqlError) as exc:
            second.execute("INSERT INTO c VALUES (4, 99, 1)")
        assert exc.value.sqlstate == "23503"
        assert second.execute("SELECT id, note FROM p ORDER BY id")["rows"] == [
            [1, "n"], [2, "n"]
        ]
    finally:
        second.close()
