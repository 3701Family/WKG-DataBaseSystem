from __future__ import annotations

import base64
import http.client
import json
import os

import pytest

from db_service.config import Config
from db_service.service import DatabaseService


class V2Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            return response.status, json.loads(payload.decode("utf-8")) if payload else None
        finally:
            conn.close()

    def login(self, username: str, password: str):
        return self.request(
            "POST", "/api/v2/sessions",
            {"username": username, "password": password},
        )

    def execute(self, sid: str, sql: str, params=None):
        body = {"sql": sql}
        if params is not None:
            body["params"] = params
        return self.request(
            "POST", f"/api/v2/sessions/{sid}/execute", body
        )


@pytest.fixture
def v2(db_dir):
    key = base64.b64encode(bytes(range(32))).decode("ascii")
    config = Config(
        host="127.0.0.1", port=0,
        data_dir=os.path.join(db_dir, "data"),
        bootstrap_admin_username="admin",
        bootstrap_admin_password="admin-pw",
        column_keys={"test-key": key},
    )
    service = DatabaseService(config)
    service.start()
    service.start_http()
    try:
        yield service, V2Client(service.http_server.port)
    finally:
        service.stop()


def test_v2_health_auth_privileges_and_default_legacy_off(v2):
    service, client = v2
    status, health = client.request("GET", "/api/v2/health")
    assert status == 200
    assert health["protocol_version"] == 2
    assert health["recovery_status"] in ("clean", "recovered")
    assert health["capabilities"]["crash_recovery"] is True
    assert health["capabilities"]["savepoints"] is True
    assert health["capabilities"]["auth"] is True
    assert len(health["capabilities"]) == 13
    assert client.request("GET", "/api/v1/health")[0] == 404

    status, error = client.login("admin", "wrong")
    assert status == 401
    assert error["error"]["code"] == "AUTH_FAILED"
    assert error["error"]["sqlstate"] == "28P01"
    status, login = client.login("admin", "admin-pw")
    assert status == 201
    assert login["current_user"] == "admin"
    assert "wkg_admin" in login["roles"]
    admin = login["session_id"]
    assert client.execute(admin, "SELECT CURRENT_USER")[1]["rows"] == [["admin"]]
    assert client.execute(admin, "CREATE TABLE t (id INT PRIMARY KEY, name TEXT)")[0] == 200
    status, catalog_rows = client.execute(
        admin, "SELECT table_name FROM information_schema.tables WHERE table_name = 't'"
    )
    assert status == 200 and catalog_rows["rows"] == [["t"]]
    status, column_rows = client.execute(
        admin, "SELECT column_name FROM information_schema.columns WHERE table_name = 't' ORDER BY ordinal_position"
    )
    assert status == 200 and column_rows["rows"] == [["id"], ["name"]]
    status, key_rows = client.execute(
        admin,
        "SELECT column_name FROM information_schema.key_column_usage "
        "WHERE table_name = 't' ORDER BY ordinal_position",
    )
    assert status == 200 and key_rows["rows"] == [["id"]]
    assert client.execute(admin, "INSERT INTO t VALUES (1, 'a')")[0] == 200
    assert client.execute(admin, "CREATE ROLE reader")[0] == 200
    assert client.execute(admin, "CREATE USER bob PASSWORD 'bob-pw'")[0] == 200
    assert client.execute(admin, "GRANT SELECT ON TABLE t TO reader")[0] == 200
    assert client.execute(admin, "GRANT reader TO bob")[0] == 200

    status, bob_login = client.login("bob", "bob-pw")
    assert status == 201
    bob = bob_login["session_id"]
    status, result = client.execute(bob, "SELECT id FROM t")
    assert status == 200 and result["rows"] == [[1]]
    status, error = client.execute(bob, "INSERT INTO t VALUES (2, 'b')")
    assert status == 400
    assert error["error"]["code"] == "SQL_ERROR"
    assert error["error"]["sqlstate"] == "42501"
    assert error["error"]["tx_state"] == "none"


def test_v2_savepoint_sequence_and_read_only(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE t (id INT PRIMARY KEY)")[0] == 200
    assert client.execute(admin, "INSERT INTO t VALUES (1)")[0] == 200
    assert client.execute(admin, "BEGIN")[1]["tx_state"] == "active"
    assert client.execute(admin, "INSERT INTO t VALUES (2)")[0] == 200
    assert client.execute(admin, "SAVEPOINT s1")[0] == 200
    assert client.execute(admin, "INSERT INTO t VALUES (3)")[0] == 200
    assert client.execute(admin, "ROLLBACK TO SAVEPOINT s1")[1]["tx_state"] == "active"
    status, result = client.execute(admin, "SELECT id FROM t ORDER BY id")
    assert result["rows"] == [[1], [2]]
    assert client.execute(admin, "RELEASE SAVEPOINT s1")[0] == 200
    assert client.execute(admin, "COMMIT")[1]["tx_state"] == "none"

    assert client.execute(admin, "CREATE SEQUENCE seq START WITH 5")[0] == 200
    assert client.execute(admin, "BEGIN")[0] == 200
    assert client.execute(admin, "SELECT nextval('seq')")[1]["rows"] == [[5]]
    assert client.execute(admin, "ROLLBACK")[1]["tx_state"] == "none"
    # nextval allocations survive transaction rollback.
    assert client.execute(admin, "SELECT nextval('seq')")[1]["rows"] == [[6]]
    assert client.execute(admin, "SELECT currval('seq')")[1]["rows"] == [[6]]

    assert client.execute(admin, "BEGIN")[0] == 200
    assert client.execute(admin, "SET TRANSACTION READ ONLY")[0] == 200
    status, error = client.execute(admin, "INSERT INTO t VALUES (9)")
    assert status == 400
    assert error["error"]["sqlstate"] == "25006"
    assert error["error"]["tx_state"] == "aborted"
    assert client.execute(admin, "ROLLBACK")[1]["tx_state"] == "none"


def test_v2_column_encryption_roundtrip(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    status, result = client.execute(
        admin, "SELECT encrypt('test-key', 'secret')"
    )
    assert status == 200
    ciphertext = result["rows"][0][0]
    status, result = client.execute(
        admin, "SELECT decrypt('test-key', $1)", [ciphertext]
    )
    assert status == 200
    assert result["rows"] == [["secret"]]
    status, error = client.execute(admin, "SELECT decrypt('test-key', $1)", ["AAAA"])
    assert status == 400
    assert error["error"]["sqlstate"] == "22000"


def test_v2_column_privileges(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE cp (a INT, b TEXT)")[0] == 200
    assert client.execute(admin, "INSERT INTO cp VALUES (1, 'x')")[0] == 200
    assert client.execute(admin, "CREATE ROLE col_reader")[0] == 200
    assert client.execute(admin, "CREATE USER carol PASSWORD 'carol-pw'")[0] == 200
    assert client.execute(admin, "GRANT SELECT (a) ON TABLE cp TO col_reader")[0] == 200
    assert client.execute(admin, "GRANT UPDATE (b) ON TABLE cp TO col_reader")[0] == 200
    assert client.execute(admin, "GRANT col_reader TO carol")[0] == 200
    status, login = client.login("carol", "carol-pw")
    assert status == 201
    carol = login["session_id"]
    assert client.execute(carol, "SELECT a FROM cp")[1]["rows"] == [[1]]
    for sql in ("SELECT b FROM cp", "SELECT * FROM cp"):
        status, error = client.execute(carol, sql)
        assert status == 400 and error["error"]["sqlstate"] == "42501"
    status, result = client.execute(carol, "UPDATE cp SET b = 'y'")
    assert status == 200 and result["affected_rows"] == 1
    status, error = client.execute(carol, "UPDATE cp SET a = 2")
    assert status == 400 and error["error"]["sqlstate"] == "42501"


def test_v2_set_role_and_outer_joins(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE ROLE joiner")[0] == 200
    assert client.execute(admin, "CREATE USER dave PASSWORD 'dave-pw'")[0] == 200
    assert client.execute(admin, "GRANT joiner TO dave")[0] == 200
    dave = client.login("dave", "dave-pw")[1]["session_id"]
    assert client.execute(dave, "SET ROLE joiner")[0] == 200
    assert client.execute(dave, "SELECT CURRENT_USER")[1]["rows"] == [["joiner"]]
    assert client.execute(dave, "RESET ROLE")[0] == 200
    assert client.execute(dave, "SELECT CURRENT_USER")[1]["rows"] == [["dave"]]
    status, error = client.execute(dave, "SET ROLE wkg_admin")
    assert status == 400 and error["error"]["sqlstate"] == "42501"

    for sql in (
        "CREATE TABLE jl (id INT, l TEXT)",
        "CREATE TABLE jr (id INT, r TEXT)",
        "INSERT INTO jl VALUES (1, 'L1')",
        "INSERT INTO jr VALUES (1, 'R1'), (2, 'R2')",
    ):
        assert client.execute(admin, sql)[0] == 200
    status, result = client.execute(
        admin,
        "SELECT jl.l, jr.r FROM jl RIGHT JOIN jr ON jl.id = jr.id ORDER BY jr.id",
    )
    assert status == 200
    assert result["rows"] == [["L1", "R1"], [None, "R2"]]
    status, result = client.execute(
        admin,
        "SELECT jl.id, jr.id FROM jl FULL JOIN jr ON jl.id = jr.id ORDER BY jl.id NULLS LAST, jr.id",
    )
    assert status == 200
    assert result["rows"] == [[1, 1], [None, 2]]


def test_v2_alter_table_rebuild_actions(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE alt (a INT PRIMARY KEY, b TEXT)")[0] == 200
    assert client.execute(admin, "INSERT INTO alt VALUES (1, 'x')")[0] == 200
    assert client.execute(admin, "ALTER TABLE alt ADD COLUMN c INT DEFAULT 5")[0] == 200
    assert client.execute(admin, "SELECT a, b, c FROM alt")[1]["rows"] == [[1, "x", 5]]
    assert client.execute(admin, "ALTER TABLE alt RENAME COLUMN b TO label")[0] == 200
    assert client.execute(admin, "SELECT label FROM alt")[1]["rows"] == [["x"]]
    assert client.execute(admin, "ALTER TABLE alt ALTER COLUMN c SET NOT NULL")[0] == 200
    assert client.execute(admin, "ALTER TABLE alt RENAME TO alt2")[0] == 200
    assert client.execute(admin, "SELECT a, c FROM alt2")[1]["rows"] == [[1, 5]]
    assert client.execute(admin, "ALTER TABLE alt2 DROP COLUMN label")[0] == 200
    assert client.execute(admin, "SELECT * FROM alt2 ORDER BY a")[1]["rows"] == [[1, 5]]


def test_v2_set_operations(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    for sql in (
        "CREATE TABLE s1 (a INT)",
        "CREATE TABLE s2 (a INT)",
        "INSERT INTO s1 VALUES (1), (2)",
        "INSERT INTO s2 VALUES (2), (3)",
    ):
        assert client.execute(admin, sql)[0] == 200
    status, result = client.execute(admin, "SELECT a FROM s1 UNION SELECT a FROM s2")
    assert status == 200 and sorted(result["rows"]) == [[1], [2], [3]]
    status, result = client.execute(admin, "SELECT a FROM s1 UNION ALL SELECT a FROM s2")
    assert status == 200 and sorted(result["rows"]) == [[1], [2], [2], [3]]
    status, result = client.execute(admin, "SELECT a FROM s1 INTERSECT SELECT a FROM s2")
    assert status == 200 and result["rows"] == [[2]]
    status, result = client.execute(admin, "SELECT a FROM s1 EXCEPT SELECT a FROM s2")
    assert status == 200 and result["rows"] == [[1]]


def test_v2_nonrecursive_cte(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE people (id INT, name TEXT)")[0] == 200
    assert client.execute(admin, "INSERT INTO people VALUES (1, 'a'), (2, 'b')")[0] == 200
    status, result = client.execute(
        admin,
        "WITH p (pid, pname) AS (SELECT id, name FROM people) "
        "SELECT pid, pname FROM p WHERE pid = 2",
    )
    assert status == 200 and result["rows"] == [[2, "b"]]
    status, result = client.execute(
        admin,
        "WITH x AS (SELECT id FROM people), y AS (SELECT id FROM x WHERE id = 1) "
        "SELECT id FROM y",
    )
    assert status == 200 and result["rows"] == [[1]]


def test_v2_sql_scalar_function(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(
        admin,
        "CREATE FUNCTION add1(x INT) RETURNS INT LANGUAGE sql AS 'SELECT x + 1'",
    )[0] == 200
    status, result = client.execute(admin, "SELECT add1(4)")
    assert status == 200 and result["rows"] == [[5]]
    status, result = client.execute(
        admin,
        "SELECT upper('abc'), length('abcd'), substring('hello', 2, 3), abs(-5)",
    )
    assert status == 200 and result["rows"] == [["ABC", 4, "ell", 5]]
    status, result = client.execute(
        admin, "SELECT coalesce(NULL, NULL, 'x'), nullif(5, 5), nullif(5, 4)"
    )
    assert status == 200 and result["rows"] == [["x", None, 5]]
    assert client.execute(admin, "DROP FUNCTION add1")[0] == 200
    status, error = client.execute(admin, "SELECT add1(4)")
    assert status == 400 and error["error"]["sqlstate"] == "42883"


def test_v2_cold_backup_and_restore(db_dir):
    from db_service.ops.backup import cold_backup, restore_backup
    from db_service.storage.engine_gateway import EngineGateway

    source = os.path.join(db_dir, "source")
    backup = os.path.join(db_dir, "backup")
    restored = os.path.join(db_dir, "restored")
    gateway = EngineGateway.open(source)
    try:
        gateway.begin()
        gateway.create_table(2, ["INT", "TEXT"])
        gateway.table_insert(2, ["INT", "TEXT"], (7, "cold"))
        gateway.commit()
    finally:
        gateway.close()
    cold_backup(source, backup)
    restore_backup(backup, restored)
    gateway = EngineGateway.open(restored)
    try:
        assert gateway.recovery_status in ("clean", "recovered")
        rows = gateway.table_scan(2, ["INT", "TEXT"], after_rid=None, limit=None)
        assert [row for _rid, row in rows] == [(7, "cold")]
    finally:
        gateway.close()


def test_v2_cli_authenticates_with_username_password(v2):
    from io import StringIO
    from db_cli.__main__ import main as cli_main

    service, _ = v2
    out, err = StringIO(), StringIO()
    code = cli_main(
        [
            "--host", "127.0.0.1", "--port", str(service.http_server.port),
            "--protocol", "v2", "--username", "admin",
            "--password", "admin-pw", "--no-banner",
            "-c", "SELECT 1 AS cli_v2_ok",
        ],
        stdin=StringIO(), stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    assert "cli_v2_ok" in out.getvalue()


def test_v2_before_insert_trigger(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE trg_t (id INT, v TEXT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION trg_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN NEW.v = ''changed''; RETURN NEW; END'",
    )
    assert status == 200, error
    status, error = client.execute(
        admin,
        "CREATE TRIGGER trg_before BEFORE INSERT ON trg_t FOR EACH ROW EXECUTE FUNCTION trg_fn()",
    )
    assert status == 200, error
    status, error = client.execute(admin, "INSERT INTO trg_t VALUES (1, 'orig')")
    assert status == 200, error
    assert client.execute(admin, "SELECT v FROM trg_t")[1]["rows"] == [["changed"]]
    assert client.execute(admin, "DROP TRIGGER trg_before ON trg_t")[0] == 200
    assert client.execute(admin, "INSERT INTO trg_t VALUES (2, 'orig2')")[0] == 200
    assert client.execute(admin, "SELECT v FROM trg_t ORDER BY id")[1]["rows"] == [["changed"], ["orig2"]]


def test_v2_trigger_if_elsif_else(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE trg_if (id INT, v TEXT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION trg_if_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN IF NEW.v IS NULL THEN NEW.v = ''fallback''; ELSE NEW.v = upper(NEW.v); END IF; RETURN NEW; END'",
    )
    assert status == 200, error
    assert client.execute(
        admin,
        "CREATE TRIGGER trg_if_tr BEFORE INSERT ON trg_if FOR EACH ROW EXECUTE FUNCTION trg_if_fn()",
    )[0] == 200
    assert client.execute(admin, "INSERT INTO trg_if VALUES (1, NULL), (2, 'abc')")[0] == 200
    assert client.execute(admin, "SELECT v FROM trg_if ORDER BY id")[1]["rows"] == [["fallback"], ["ABC"]]


def test_v2_trigger_declare_variables(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE trg_decl (id INT, v TEXT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION trg_decl_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'DECLARE prefix TEXT := ''pre-''; BEGIN prefix := prefix || NEW.v; NEW.v := prefix; RETURN NEW; END'",
    )
    assert status == 200, error
    assert client.execute(
        admin,
        "CREATE TRIGGER trg_decl_tr BEFORE INSERT ON trg_decl FOR EACH ROW EXECUTE FUNCTION trg_decl_fn()",
    )[0] == 200
    status, error = client.execute(admin, "INSERT INTO trg_decl VALUES (1, 'abc')")
    assert status == 200, error
    assert client.execute(admin, "SELECT v FROM trg_decl")[1]["rows"] == [["pre-abc"]]


def test_v2_trigger_while_loop(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE trg_while (id INT, v INT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION trg_while_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'DECLARE i INT := 0; s INT := 0; BEGIN WHILE i < 5 LOOP i := i + 1; s := s + i; END LOOP; NEW.v := s; RETURN NEW; END'",
    )
    assert status == 200, error
    assert client.execute(
        admin,
        "CREATE TRIGGER trg_while_tr BEFORE INSERT ON trg_while FOR EACH ROW EXECUTE FUNCTION trg_while_fn()",
    )[0] == 200
    status, error = client.execute(admin, "INSERT INTO trg_while VALUES (1, 0)")
    assert status == 200, error
    assert client.execute(admin, "SELECT v FROM trg_while")[1]["rows"] == [[15]]


def test_v2_trigger_for_range_loop(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE trg_for (id INT, v INT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION trg_for_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'DECLARE s INT := 0; BEGIN FOR i IN 1..5 LOOP s := s + i; END LOOP; NEW.v := s; RETURN NEW; END'",
    )
    assert status == 200, error
    assert client.execute(
        admin,
        "CREATE TRIGGER trg_for_tr BEFORE INSERT ON trg_for FOR EACH ROW EXECUTE FUNCTION trg_for_fn()",
    )[0] == 200
    status, error = client.execute(admin, "INSERT INTO trg_for VALUES (1, 0)")
    assert status == 200, error
    assert client.execute(admin, "SELECT v FROM trg_for")[1]["rows"] == [[15]]


def test_v2_trigger_can_execute_dml(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE audit_log (id INT, action TEXT)")[0] == 200
    assert client.execute(admin, "CREATE TABLE items (id INT, name TEXT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION audit_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN INSERT INTO audit_log VALUES (NEW.id, TG_OP); RETURN NEW; END'",
    )
    assert status == 200, error
    assert client.execute(
        admin,
        "CREATE TRIGGER audit_tr BEFORE INSERT ON items FOR EACH ROW EXECUTE FUNCTION audit_fn()",
    )[0] == 200
    status, error = client.execute(admin, "INSERT INTO items VALUES (7, 'item')")
    assert status == 200, error
    assert client.execute(admin, "SELECT id, action FROM audit_log")[1]["rows"] == [[7, "INSERT"]]


def test_v2_trigger_select_into_variable(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    for sql in (
        "CREATE TABLE si_items (id INT)",
        "INSERT INTO si_items VALUES (1), (2)",
        "CREATE TABLE si_stats (id INT, total INT)",
    ):
        assert client.execute(admin, sql)[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION si_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'DECLARE n INT; BEGIN SELECT count(*) INTO n FROM si_items; NEW.total := n; RETURN NEW; END'",
    )
    assert status == 200, error
    assert client.execute(
        admin,
        "CREATE TRIGGER si_tr BEFORE INSERT ON si_stats FOR EACH ROW EXECUTE FUNCTION si_fn()",
    )[0] == 200
    status, error = client.execute(admin, "INSERT INTO si_stats VALUES (1, 0)")
    assert status == 200, error
    assert client.execute(admin, "SELECT total FROM si_stats")[1]["rows"] == [[2]]


def test_v2_statement_level_trigger_fires_once(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE st_audit (id INT, action TEXT)")[0] == 200
    assert client.execute(admin, "CREATE TABLE st_items (id INT)")[0] == 200
    status, error = client.execute(
        admin,
        "CREATE FUNCTION st_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN INSERT INTO st_audit VALUES (999, TG_OP); RETURN NULL; END'",
    )
    assert status == 200, error
    status, error = client.execute(
        admin,
        "CREATE TRIGGER st_tr BEFORE INSERT ON st_items FOR EACH STATEMENT EXECUTE FUNCTION st_fn()",
    )
    assert status == 200, error
    assert client.execute(admin, "INSERT INTO st_items VALUES (1), (2), (3)")[0] == 200
    assert client.execute(admin, "SELECT id, action FROM st_audit")[1]["rows"] == [[999, "INSERT"]]


def test_v2_function_overloads_by_argument_type(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    for sql in (
        "CREATE FUNCTION ov(x INT) RETURNS INT LANGUAGE sql AS 'SELECT x + 1'",
        "CREATE FUNCTION ov(x TEXT) RETURNS TEXT LANGUAGE sql AS 'SELECT upper(x)'",
    ):
        status, error = client.execute(admin, sql)
        assert status == 200, error
    assert client.execute(admin, "SELECT ov(4)")[1]["rows"] == [[5]]
    assert client.execute(admin, "SELECT ov('abc')")[1]["rows"] == [["ABC"]]
    assert client.execute(admin, "DROP FUNCTION ov(TEXT)")[0] == 200
    assert client.execute(admin, "SELECT ov(4)")[1]["rows"] == [[5]]
    status, error = client.execute(admin, "SELECT ov('abc')")
    assert status == 400 and error["error"]["sqlstate"] == "42883"


def test_v2_serial_columns_assign_nextval_defaults(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    status, error = client.execute(admin, "CREATE TABLE serial_t (id SERIAL PRIMARY KEY, label TEXT)")
    assert status == 200, error
    assert client.execute(admin, "INSERT INTO serial_t(label) VALUES ('a'), ('b')")[0] == 200
    assert client.execute(admin, "SELECT id, label FROM serial_t ORDER BY id")[1]["rows"] == [[1, "a"], [2, "b"]]


def test_v2_grant_execute_on_function(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(
        admin, "CREATE FUNCTION grant_fn(x INT) RETURNS INT LANGUAGE sql AS 'SELECT x + 2'"
    )[0] == 200
    assert client.execute(admin, "CREATE ROLE exec_role")[0] == 200
    assert client.execute(admin, "CREATE USER eve PASSWORD 'eve-pw'")[0] == 200
    assert client.execute(admin, "GRANT exec_role TO eve")[0] == 200
    status, error = client.execute(admin, "GRANT EXECUTE ON FUNCTION grant_fn TO exec_role")
    assert status == 200, error
    eve = client.login("eve", "eve-pw")[1]["session_id"]
    status, result = client.execute(eve, "SELECT grant_fn(3)")
    assert status == 200 and result["rows"] == [[5]]


def test_v2_foreign_key_cascade_actions(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    for sql in (
        "CREATE TABLE fk_parent (id INT PRIMARY KEY)",
        "CREATE TABLE fk_child (id INT, pid INT REFERENCES fk_parent(id) ON DELETE CASCADE ON UPDATE CASCADE)",
        "INSERT INTO fk_parent VALUES (1)",
        "INSERT INTO fk_child VALUES (10, 1)",
        "UPDATE fk_parent SET id = 2 WHERE id = 1",
    ):
        status, error = client.execute(admin, sql)
        assert status == 200, error
    assert client.execute(admin, "SELECT pid FROM fk_child")[1]["rows"] == [[2]]
    assert client.execute(admin, "DELETE FROM fk_parent WHERE id = 2")[0] == 200
    assert client.execute(admin, "SELECT id FROM fk_child")[1]["rows"] == []


def test_v2_alter_table_add_constraints(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    for sql in (
        "CREATE TABLE ac (a INT, b INT, c INT)",
        "INSERT INTO ac VALUES (1, 2, 3)",
        "ALTER TABLE ac ADD CONSTRAINT ac_pk PRIMARY KEY (a)",
        "ALTER TABLE ac ADD CONSTRAINT ac_u UNIQUE (b)",
        "ALTER TABLE ac ADD CONSTRAINT ac_ck CHECK (c > 0)",
        "CREATE TABLE ac_parent (id INT PRIMARY KEY)",
        "INSERT INTO ac_parent VALUES (3)",
        "ALTER TABLE ac ADD CONSTRAINT ac_fk FOREIGN KEY (c) REFERENCES ac_parent(id) ON DELETE CASCADE",
    ):
        status, error = client.execute(admin, sql)
        assert status == 200, (sql, error)
    assert client.execute(admin, "DELETE FROM ac_parent WHERE id = 3")[0] == 200
    assert client.execute(admin, "SELECT a FROM ac")[1]["rows"] == []


def test_v2_alter_column_type_casts_existing_rows(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(admin, "CREATE TABLE att (id INT PRIMARY KEY, v TEXT)")[0] == 200
    assert client.execute(admin, "INSERT INTO att VALUES (1, '42')")[0] == 200
    status, error = client.execute(admin, "ALTER TABLE att ALTER COLUMN v TYPE INT")
    assert status == 200, error
    status, result = client.execute(admin, "SELECT v FROM att")
    assert status == 200 and result["rows"] == [[42]]
    assert result["columns"][0]["type_code"] == "INT"


def test_v2_drop_constraint_removes_physical_index(v2):
    _, client = v2
    admin = client.login("admin", "admin-pw")[1]["session_id"]
    assert client.execute(
        admin, "CREATE TABLE dc (id INT, v INT, CONSTRAINT dc_u UNIQUE (v), CONSTRAINT dc_ck CHECK (v > 0))"
    )[0] == 200
    assert client.execute(admin, "INSERT INTO dc VALUES (1, 5)")[0] == 200
    assert client.execute(admin, "ALTER TABLE dc DROP CONSTRAINT dc_u")[0] == 200
    assert client.execute(admin, "INSERT INTO dc VALUES (2, 5)")[0] == 200
    assert client.execute(admin, "ALTER TABLE dc DROP CONSTRAINT dc_ck")[0] == 200
    assert client.execute(admin, "INSERT INTO dc VALUES (3, -1)")[0] == 200
