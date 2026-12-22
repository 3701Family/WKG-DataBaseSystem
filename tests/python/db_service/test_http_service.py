from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time

import pytest

from db_service.config import Config
from db_service.service import DatabaseService


class Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(
        self,
        method: str,
        path: str,
        body=None,
        *,
        raw: bytes | None = None,
        content_type: str | None = "application/json",
        headers: dict | None = None,
    ):
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            data = None
        request_headers = dict(headers or {})
        if data is not None and content_type is not None:
            request_headers.setdefault("Content-Type", content_type)
        if data is not None:
            request_headers.setdefault("Content-Length", str(len(data)))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=data, headers=request_headers)
            response = connection.getresponse()
            payload = response.read()
            response_headers = {name.lower(): value for name, value in response.getheaders()}
            return response.status, response_headers, payload
        finally:
            connection.close()

    def json(self, method: str, path: str, body=None, **kwargs):
        status, headers, payload = self.request(method, path, body, **kwargs)
        return status, headers, json.loads(payload.decode("utf-8"))

    def create_session(self, name="tester") -> str:
        status, _, data = self.json("POST", "/api/v1/sessions", {"client_name": name})
        assert status == 201
        return data["session_id"]

    def execute(self, session_id: str, sql: str, params=None, max_rows=None):
        body = {"sql": sql}
        if params is not None:
            body["params"] = params
        if max_rows is not None:
            body["max_rows"] = max_rows
        return self.json("POST", f"/api/v1/sessions/{session_id}/execute", body)

    def script(self, session_id: str, sql: str, max_rows=None):
        body = {"sql": sql}
        if max_rows is not None:
            body["max_rows"] = max_rows
        return self.json("POST", f"/api/v1/sessions/{session_id}/script", body)


def start_service(db_dir, **overrides):
    options = dict(host="127.0.0.1", port=0, data_dir=os.path.join(db_dir, "data"))
    options.setdefault("bootstrap_admin_username", "admin")
    options.setdefault("bootstrap_admin_password", "admin")
    options.setdefault("enable_v1_legacy", True)
    options.update(overrides)
    service = DatabaseService(Config(**options))
    service.start()
    service.start_http()
    return service, Client(service.http_server.port)


@pytest.fixture
def environment(db_dir):
    service, client = start_service(db_dir)
    try:
        yield service, client, db_dir
    finally:
        service.stop()


def test_health_sessions_routing_and_media_types(environment):
    service, client, _ = environment
    status, headers, body = client.json("GET", "/api/v1/health")
    assert status == 200
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert body == {
        "status": "ok",
        "protocol_version": 1,
        "limits": {
            "max_request_bytes": 1_048_576,
            "max_rows": 10_000,
            "default_max_rows": 1_000,
        },
    }

    status, headers, body = client.json("GET", "/api/v1/unknown")
    assert status == 404 and body["error"]["code"] == "ROUTE_NOT_FOUND"
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert body["error"]["tx_state"] is None and body["error"]["sqlstate"] is None

    status, headers, body = client.json("POST", "/api/v1/health")
    assert status == 405 and body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert headers["allow"] == "GET"
    status, headers, body = client.json("GET", "/api/v1/sessions")
    assert status == 405 and headers["allow"] == "POST"

    status, _, created = client.json("POST", "/api/v1/sessions", {})
    assert status == 201
    sid = created["session_id"]
    assert sid.startswith("s_") and len(sid) > 20
    assert created == {"session_id": sid, "protocol_version": 1, "tx_state": "none"}
    # POST /sessions with an omitted body is equivalent to {}.
    status, _, payload = client.request("POST", "/api/v1/sessions", headers={})
    assert status == 201
    status, headers, raw = client.request(
        "DELETE", f"/api/v1/sessions/{sid}"
    )
    assert status == 204 and raw == b""
    status, _, body = client.execute(sid, "SELECT 1")
    assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
    status, _, body = client.json("DELETE", f"/api/v1/sessions/{sid}")
    assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"

    status, _, body = client.json("POST", "/api/v1/sessions", {"client_name": "x" * 101})
    assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
    status, _, body = client.json("POST", "/api/v1/sessions", {"unknown": 1})
    assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
    raw = b'{"client_name": 1}'
    status, _, payload = client.request(
        "POST", "/api/v1/sessions", raw=raw, content_type="text/plain"
    )
    assert status == 415
    assert json.loads(payload)["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"
    status, _, payload = client.request(
        "POST", "/api/v1/sessions", raw=b"{bad"
    )
    assert status == 400
    assert json.loads(payload)["error"]["code"] == "INVALID_REQUEST"
    status, _, payload = client.request(
        "POST", "/api/v1/sessions", raw=raw, content_type=None
    )
    assert status == 415


def test_execute_shapes_limits_and_sql_errors(environment):
    _, client, _ = environment
    sid = client.create_session()
    status, _, body = client.execute(sid, "SELECT 1 AS x, 'a' AS y")
    assert status == 200
    assert body == {
        "kind": "rows",
        "columns": [
            {"name": "x", "type_code": "INT", "type_name": "integer"},
            {"name": "y", "type_code": "TEXT", "type_name": "text"},
        ],
        "rows": [[1, "a"]],
        "affected_rows": None,
        "truncated": False,
        "tx_state": "none",
    }
    # Empty and multi-statement /execute are INVALID_REQUEST.
    for sql in ("", "  ;; -- only a comment", "SELECT 1; SELECT 2"):
        status, _, body = client.execute(sid, sql)
        assert status == 400
        assert body["error"]["code"] == "INVALID_REQUEST"
        assert body["error"]["tx_state"] == "none"
    status, _, body = client.execute(sid, "SELECT 1;;")
    assert status == 200

    bad_payloads = [
        {},
        {"sql": 1},
        {"sql": "SELECT 1", "unknown": 1},
        {"sql": "SELECT 1", "max_rows": -1},
        {"sql": "SELECT 1", "max_rows": 10_001},
        {"sql": "SELECT 1", "max_rows": True},
        {"sql": "SELECT 1", "max_rows": "1"},
        {"sql": "SELECT 1", "params": {}},
        {"sql": "SELECT 1", "params": [{"a": 1}]},
        {"sql": "SELECT 1", "params": [[1]]},
    ]
    for payload in bad_payloads:
        status, _, body = client.json(
            "POST", f"/api/v1/sessions/{sid}/execute", payload
        )
        assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
        assert body["error"]["tx_state"] == "none"

    status, _, raw = client.request(
        "POST",
        f"/api/v1/sessions/{sid}/execute",
        raw=b'{"sql":',
    )
    assert status == 400
    assert json.loads(raw)["error"]["code"] == "INVALID_REQUEST"
    status, headers, raw = client.request(
        "POST",
        f"/api/v1/sessions/{sid}/execute",
        raw=b'{"sql":"SELECT 1"}',
        content_type="text/plain",
    )
    assert status == 415
    assert headers["content-type"] == "application/json; charset=utf-8"

    for sql, state in (
        ("SELEC 1", "42601"),
        ("SELECT * FROM missing_table", "42P01"),
        ("SELECT missing_column FROM (SELECT 1) q", "42703"),
        ("SELECT $1::INT", "08P01"),
        ("SELECT $1::NUMERIC", "42804"),
        ("SELECT $1::BYTEA", "22P02"),
    ):
        params = [12] if sql == "SELECT $1::NUMERIC" else None
        if sql == "SELECT $1::BYTEA":
            params = ["!!!"]
        status, _, body = client.execute(sid, sql, params)
        assert status == 400
        assert body["error"]["code"] == "SQL_ERROR"
        assert body["error"]["sqlstate"] == state
        assert body["error"]["tx_state"] == "none"
        assert "statement_index" not in body["error"]


def test_limits_override_and_too_large_request(db_dir):
    service, client = start_service(
        db_dir, max_request_bytes=256, max_rows=5, default_max_rows=2
    )
    try:
        status, _, body = client.json("GET", "/api/v1/health")
        assert body["limits"] == {
            "max_request_bytes": 256,
            "max_rows": 5,
            "default_max_rows": 2,
        }
        sid = client.create_session()
        status, _, body = client.execute(sid, "SELECT 1 UNION SELECT 2")  # unsupported SQL
        assert status == 400 and body["error"]["code"] == "SQL_ERROR"
        status, _, body = client.execute(sid, "SELECT 1", max_rows=6)
        assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
        big = {"sql": "SELECT '" + "x" * 300 + "'"}
        status, _, payload = client.request(
            "POST", f"/api/v1/sessions/{sid}/execute", body=big
        )
        assert status == 413
        assert json.loads(payload)["error"]["code"] == "REQUEST_TOO_LARGE"
        # The session remains usable after a rejected oversized request.
        status, _, body = client.execute(sid, "SELECT 1", max_rows=0)
        assert status == 200 and body["rows"] == [] and body["truncated"] is True
    finally:
        service.stop()


def test_transactions_abort_delete_and_restart_persistence(environment):
    service, client, db_dir = environment
    sid = client.create_session()
    status, _, body = client.execute(
        sid, "CREATE TABLE t (id INT PRIMARY KEY, name TEXT UNIQUE, n INT CHECK (n > 0))"
    )
    assert status == 200 and body == {
        "kind": "command",
        "columns": [],
        "rows": [],
        "affected_rows": None,
        "truncated": False,
        "tx_state": "none",
    }
    status, _, body = client.execute(sid, "START TRANSACTION")
    assert status == 200 and body["tx_state"] == "active"
    status, _, body = client.execute(sid, "START TRANSACTION")
    assert status == 200 and body["tx_state"] == "active"
    status, _, body = client.execute(
        sid, "INSERT INTO t VALUES (1, 'a', 1), (2, 'b', 2) RETURNING id"
    )
    assert body["kind"] == "rows" and body["rows"] == [[1], [2]]
    assert body["affected_rows"] == 2 and body["tx_state"] == "active"
    status, _, body = client.execute(sid, "INSERT INTO t VALUES (1, 'c', 3)")
    assert status == 400
    assert body["error"] == {
        "code": "SQL_ERROR",
        "sqlstate": "23505",
        "message": body["error"]["message"],
        "tx_state": "aborted",
    }
    status, _, body = client.execute(sid, "SELECT * FROM t")
    assert status == 400 and body["error"]["sqlstate"] == "25P02"
    assert body["error"]["tx_state"] == "aborted"
    status, _, body = client.execute(sid, "COMMIT")
    assert status == 400 and body["error"]["sqlstate"] == "25P02"
    status, _, body = client.execute(sid, "ROLLBACK")
    assert status == 200 and body["tx_state"] == "none"
    status, _, body = client.execute(sid, "SELECT count(*) FROM t")
    assert body["rows"] == [[0]]
    # COMMIT/ROLLBACK with no explicit transaction are harmless no-ops.
    for sql in ("COMMIT", "ROLLBACK"):
        status, _, body = client.execute(sid, sql)
        assert status == 200 and body["tx_state"] == "none"
        assert body["affected_rows"] is None

    # A successful explicit transaction commits and survives DELETE/close.
    client.execute(sid, "START TRANSACTION")
    client.execute(sid, "INSERT INTO t VALUES (10, 'kept', 5)")
    status, _, body = client.execute(sid, "COMMIT")
    assert status == 200 and body["tx_state"] == "none"
    status, _, body = client.execute(sid, "SELECT id FROM t")
    assert body["rows"] == [[10]]

    # DELETE rolls back an active transaction and releases the session.
    sid2 = client.create_session()
    client.execute(sid2, "START TRANSACTION")
    client.execute(sid2, "INSERT INTO t VALUES (11, 'rolled', 1)")
    status, _, raw = client.request("DELETE", f"/api/v1/sessions/{sid2}")
    assert status == 204 and raw == b""
    status, _, body = client.execute(sid2, "SELECT 1")
    assert status == 404
    status, _, body = client.execute(sid, "SELECT id FROM t ORDER BY id")
    assert body["rows"] == [[10]]

    # Restart: memory sessions vanish, committed data remains.
    service.stop()
    service2, client2 = start_service(db_dir)
    try:
        status, _, body = client2.execute(sid, "SELECT 1")
        assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
        new_sid = client2.create_session()
        status, _, body = client2.execute(new_sid, "SELECT id FROM t")
        assert body["rows"] == [[10]]
    finally:
        service2.stop()


def test_script_success_failure_and_statement_index(environment):
    _, client, _ = environment
    sid = client.create_session()
    status, _, body = client.script(
        sid,
        "CREATE TABLE sc (id INT PRIMARY KEY, label TEXT);"
        "INSERT INTO sc VALUES (1, 'a'), (2, 'b'), (3, 'c');"
        "SELECT id, label FROM sc ORDER BY id; -- trailing ; in comment\n"
        "SELECT ';' AS semi;;",
    )
    assert status == 200
    assert body["tx_state"] == "none"
    assert len(body["results"]) == 4
    assert all("tx_state" not in item for item in body["results"])
    assert body["results"][0]["kind"] == "command"
    assert body["results"][1]["affected_rows"] == 3
    assert body["results"][2]["rows"] == [[1, "a"], [2, "b"], [3, "c"]]
    assert body["results"][3]["rows"] == [[";"]]

    status, _, body = client.script(sid, "SELECT id FROM sc ORDER BY id", max_rows=2)
    assert status == 200 and body["results"][0]["rows"] == [[1], [2]]
    assert body["results"][0]["truncated"] is True

    status, _, body = client.script(
        sid, "SELECT id FROM sc ORDER BY id; SELECT id FROM sc ORDER BY id DESC", max_rows=2
    )
    assert [item["truncated"] for item in body["results"]] == [True, True]
    assert body["results"][1]["rows"] == [[3], [2]]

    for payload in (
        {"sql": ";; -- empty"},
        {"sql": "SELECT 1", "params": []},
        {"sql": 1},
        {"sql": "SELECT 1", "max_rows": -1},
    ):
        status, _, body = client.json(
            "POST", f"/api/v1/sessions/{sid}/script", payload
        )
        assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
    status, _, body = client.script(sid, "SELECT '$1' AS s; SELECT 2")
    assert status == 200 and body["results"][0]["rows"] == [["$1"]]
    status, _, body = client.script(sid, "SELECT 1; SELECT $1::INT; SELECT 3")
    assert status == 400
    assert body["error"]["code"] == "SQL_ERROR"
    assert body["error"]["sqlstate"] == "08P01"
    assert body["error"]["statement_index"] == 1
    assert body["error"]["tx_state"] == "none"
    assert "results" not in body

    # Auto-commit script: earlier statements stay committed after a failure.
    status, _, body = client.script(
        sid,
        "INSERT INTO sc VALUES (4, 'd');"
        "INSERT INTO sc VALUES (5, 'e');"
        "INSERT INTO sc VALUES (4, 'dup');"
        "INSERT INTO sc VALUES (6, 'not-run');",
    )
    assert status == 400
    assert body["error"]["code"] == "SQL_ERROR"
    assert body["error"]["sqlstate"] == "23505"
    assert body["error"]["statement_index"] == 2
    assert body["error"]["tx_state"] == "none"
    status, _, result = client.execute(sid, "SELECT id FROM sc ORDER BY id")
    assert result["rows"] == [[1], [2], [3], [4], [5]]

    # Explicit transaction script: failure aborts and stop; ROLLBACK removes all.
    status, _, body = client.script(
        sid,
        "START TRANSACTION;"
        "INSERT INTO sc VALUES (20, 'x');"
        "INSERT INTO sc VALUES (1, 'duplicate');"
        "INSERT INTO sc VALUES (21, 'not-run');",
    )
    assert status == 400
    assert body["error"]["statement_index"] == 2
    assert body["error"]["tx_state"] == "aborted"
    status, _, body = client.execute(sid, "SELECT 1")
    assert body["error"]["sqlstate"] == "25P02"
    status, _, body = client.script(sid, "ROLLBACK; SELECT 1 AS ok")
    assert status == 200 and body["tx_state"] == "none"
    assert body["results"][1]["rows"] == [[1]]
    status, _, result = client.execute(sid, "SELECT id FROM sc ORDER BY id")
    assert result["rows"] == [[1], [2], [3], [4], [5]]

    # Script holding an active transaction keeps execution rights afterwards.
    status, _, body = client.script(
        sid, "START TRANSACTION; INSERT INTO sc VALUES (30, 'pending');"
    )
    assert status == 200 and body["tx_state"] == "active"
    other = client.create_session()
    status, headers, body = client.execute(other, "SELECT 1")
    assert status == 409 and body["error"]["code"] == "DB_BUSY"
    assert headers["retry-after"] == "1"
    status, _, body = client.execute(sid, "COMMIT")
    assert status == 200 and body["tx_state"] == "none"
    status, _, body = client.execute(other, "SELECT id FROM sc WHERE id = 30")
    assert body["rows"] == [[30]]


def test_session_busy_db_busy_and_retry_headers(environment):
    service, client, _ = environment
    sid = client.create_session()
    other = client.create_session()
    started = threading.Event()
    release = threading.Event()
    original = service.executor.execute

    def slow(ast, params=None):
        started.set()
        assert release.wait(5)
        return original(ast, params)

    service.executor.execute = slow
    results = {}

    def first():
        results["first"] = client.execute(sid, "SELECT 1 AS x")

    thread = threading.Thread(target=first)
    thread.start()
    assert started.wait(5)
    status, _, body = client.execute(sid, "SELECT 2")
    assert status == 409 and body["error"]["code"] == "SESSION_BUSY"
    assert body["error"]["tx_state"] == "none"
    status, headers, body = client.execute(other, "SELECT 3")
    assert status == 409 and body["error"]["code"] == "DB_BUSY"
    assert headers["retry-after"] == "1"
    assert body["error"]["tx_state"] == "none"
    # health and session creation are not blocked by DB_BUSY.
    status, _, body = client.json("GET", "/api/v1/health")
    assert status == 200 and body["status"] == "ok"
    status, _, body = client.json("POST", "/api/v1/sessions", {})
    assert status == 201
    status, _, _ = client.request("DELETE", f"/api/v1/sessions/{other}")
    assert status == 204
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    status, _, body = results["first"]
    assert status == 200 and body["rows"] == [[1]]
    # The execution right was released after the autocommit statement.
    other2 = client.create_session()
    status, _, body = client.execute(other2, "SELECT 1")
    assert status == 200

    # An explicit transaction blocks another session until ROLLBACK/COMMIT.
    client.execute(sid, "START TRANSACTION")
    status, headers, body = client.execute(other2, "SELECT 1")
    assert status == 409 and body["error"]["code"] == "DB_BUSY"
    assert headers["retry-after"] == "1"
    client.execute(sid, "ROLLBACK")
    status, _, body = client.execute(other2, "SELECT 1")
    assert status == 200
    service.executor.execute = original


def test_internal_error_invalidates_sessions_and_health(environment):
    service, client, _ = environment
    sid = client.create_session()
    other = client.create_session()
    original = service.executor.execute

    def boom(ast, params=None):
        raise RuntimeError("sensitive /internal/path traceback")

    service.executor.execute = boom
    status, _, body = client.execute(sid, "SELECT 1")
    assert status == 500
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert body["error"]["sqlstate"] is None
    assert body["error"]["tx_state"] is None
    assert "sensitive" not in json.dumps(body)
    assert "Traceback" not in json.dumps(body)
    status, _, body = client.json("GET", "/api/v1/health")
    assert status == 503 and body["error"]["code"] == "SERVICE_UNAVAILABLE"
    for session in (sid, other):
        status, _, body = client.execute(session, "SELECT 1")
        assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
    status, _, body = client.json("POST", "/api/v1/sessions", {})
    assert status == 503 and body["error"]["code"] == "SERVICE_UNAVAILABLE"
    service.executor.execute = original


def test_protocol_failures_do_not_abort_active_transaction(environment):
    _, client, _ = environment
    sid = client.create_session()
    client.execute(sid, "CREATE TABLE pt (id INT PRIMARY KEY)")
    status, _, body = client.execute(sid, "START TRANSACTION")
    assert status == 200 and body["tx_state"] == "active"
    client.execute(sid, "INSERT INTO pt VALUES (1)")

    bad = {"sql": "SELECT 1", "unknown": True}
    status, _, body = client.json(
        "POST", f"/api/v1/sessions/{sid}/execute", bad
    )
    assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
    assert body["error"]["tx_state"] == "active"
    status, _, body = client.execute(sid, "")
    assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
    assert body["error"]["tx_state"] == "active"
    status, _, raw = client.request(
        "POST",
        f"/api/v1/sessions/{sid}/execute",
        raw=b'{"sql":',
    )
    assert status == 400
    assert json.loads(raw)["error"]["code"] == "INVALID_REQUEST"
    assert json.loads(raw)["error"]["tx_state"] == "active"
    # The transaction is still usable and the inserted row is visible to it.
    status, _, body = client.execute(sid, "SELECT count(*) FROM pt")
    assert status == 200 and body["rows"] == [[1]] and body["tx_state"] == "active"
    status, _, body = client.execute(sid, "COMMIT")
    assert status == 200 and body["tx_state"] == "none"

    # A SQL error in active state does abort the transaction.
    status, _, body = client.execute(sid, "START TRANSACTION")
    status, _, body = client.execute(sid, "SELEC")
    assert status == 400 and body["error"]["sqlstate"] == "42601"
    assert body["error"]["tx_state"] == "aborted"
    status, _, body = client.execute(sid, "SELECT 1")
    assert status == 400 and body["error"]["sqlstate"] == "25P02"
    status, _, body = client.execute(sid, "ROLLBACK")
    assert status == 200 and body["tx_state"] == "none"


def test_script_lexical_error_index_and_keepalive(db_dir):
    service, client = start_service(db_dir, max_request_bytes=2048)
    try:
        sid = client.create_session()
        status, _, body = client.script(
            sid, "SELECT 1; -- comment \n SELECT 'unterminated"
        )
        assert status == 400
        assert body["error"]["code"] == "SQL_ERROR"
        assert body["error"]["sqlstate"] == "42601"
        assert body["error"]["statement_index"] == 1
        assert body["error"]["tx_state"] == "none"

        # Oversized and wrong-media-type requests on an active session report
        # the current tx_state without changing it.
        client.execute(sid, "CREATE TABLE kt (id INT PRIMARY KEY)")
        client.execute(sid, "START TRANSACTION")
        client.execute(sid, "INSERT INTO kt VALUES (1)")
        status, _, payload = client.request(
            "POST",
            f"/api/v1/sessions/{sid}/execute",
            raw=json.dumps({"sql": "SELECT 1", "params": ["x" * 3000]}).encode(),
        )
        assert status == 413
        error = json.loads(payload)["error"]
        assert error["code"] == "REQUEST_TOO_LARGE"
        assert error["tx_state"] == "active"
        status, _, payload = client.request(
            "POST",
            f"/api/v1/sessions/{sid}/execute",
            raw=b'{"sql":"SELECT 1"}',
            content_type="text/plain",
        )
        assert status == 415
        error = json.loads(payload)["error"]
        assert error["code"] == "UNSUPPORTED_MEDIA_TYPE"
        assert error["tx_state"] == "active"
        assert client.execute(sid, "SELECT count(*) FROM kt")[2]["rows"] == [[1]]
        assert client.execute(sid, "COMMIT")[2]["tx_state"] == "none"
    finally:
        service.stop()


    # Reuse a keep-alive connection for several requests and use chunked input.
    service, client = start_service(db_dir)
    try:
        connection = http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)
        try:
            connection.request("GET", "/api/v1/health")
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["status"] == "ok"

            connection.request(
                "POST",
                "/api/v1/sessions",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            assert response.status == 201
            sid = json.loads(response.read())["session_id"]

            chunks = iter([b'{"sql":', b'"SELECT 42 AS x"}'])
            connection.request(
                "POST",
                f"/api/v1/sessions/{sid}/execute",
                body=chunks,
                headers={"Content-Type": "application/json"},
                encode_chunked=True,
            )
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["rows"] == [[42]]

            connection.request("DELETE", f"/api/v1/sessions/{sid}")
            response = connection.getresponse()
            assert response.status == 204
            assert response.read() == b""

            connection.request("GET", "/api/v1/health")
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["status"] == "ok"
        finally:
            connection.close()
    finally:
        service.stop()


def test_client_disconnect_does_not_invalidate_session_or_service(environment):
    service, client, _ = environment
    sid = client.create_session()
    status, _, _ = client.execute(sid, "CREATE TABLE disc (id INT PRIMARY KEY)")
    assert status == 200
    body = json.dumps({"sql": "INSERT INTO disc VALUES (1)"}).encode("utf-8")
    request = (
        f"POST /api/v1/sessions/{sid}/execute HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body
    connection = socket.create_connection(("127.0.0.1", client.port), timeout=5)
    try:
        connection.sendall(request)
        # Close normally after sending the full request, without reading the
        # response.  The server may fail to write the response, but this must
        # never be treated as a database/service failure.
        connection.close()
    finally:
        try:
            connection.close()
        except OSError:
            pass

    deadline = time.time() + 5
    observed = None
    while time.time() < deadline:
        status, _, result = client.execute(sid, "SELECT count(*) FROM disc")
        if status == 200:
            observed = result["rows"]
            if observed == [[1]]:
                break
        time.sleep(0.05)
    assert observed == [[1]]
    status, _, health = client.json("GET", "/api/v1/health")
    assert status == 200 and health["status"] == "ok"
    status, _, result = client.execute(sid, "SELECT id FROM disc")
    assert status == 200 and result["rows"] == [[1]]


def test_acceptance_parameter_types_and_nulls_over_http(environment):
    _, client, _ = environment
    sid = client.create_session()
    status, _, body = client.execute(
        sid,
        "CREATE TABLE typed (id INT PRIMARY KEY, flag BOOL, big BIGINT, amount NUMERIC(10,2), "
        "txt TEXT, d DATE, ts TIMESTAMP WITH TIME ZONE, "
        "ntz TIMESTAMP WITHOUT TIME ZONE, raw BYTEA)",
    )
    assert status == 200
    status, _, body = client.execute(
        sid,
        "INSERT INTO typed VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING *",
        [
            1,
            True,
            9_007_199_254_740_992,
            "95.50",
            "张三",
            "2026-12-22",
            "2026-12-22T11:42:27.123456+08:00",
            "2026-12-22T11:42:27.123456",
            "AQID",
        ],
    )
    assert status == 200
    assert [column["type_code"] for column in body["columns"]] == [
        "INT",
        "BOOL",
        "INT",
        "DECIMAL",
        "TEXT",
        "DATE",
        "TIMESTAMP",
        "TIMESTAMP_NTZ",
        "BYTES",
    ]
    assert body["rows"] == [
        [
            1,
            True,
            "9007199254740992",
            "95.50",
            "张三",
            "2026-12-22",
            "2026-12-22T03:42:27.123456Z",
            "2026-12-22T11:42:27.123456",
            "AQID",
        ]
    ]
    status, _, body = client.execute(
        sid, "SELECT $1::TEXT AS a, $2::INT AS b", [None, None]
    )
    assert status == 200 and body["rows"] == [[None, None]]
    status, _, body = client.execute(sid, "SELECT $1::INT AS v", ["42"])
    assert status == 200 and body["rows"] == [[42]]
    for sql, params, sqlstate in (
        ("SELECT $1::INT", [9_223_372_036_854_775_808], "22003"),
        ("SELECT $1::NUMERIC", [95.5], "42804"),
        ("SELECT $1::BYTEA", ["not-base64!"], "22P02"),
        ("SELECT $1::DATE", ["2026-02-30"], "22008"),
        ("SELECT $1::TIMESTAMPTZ", ["2026-12-22T11:42:27"], "22007"),
    ):
        status, _, body = client.execute(sid, sql, params)
        assert status == 400, (sql, body)
        assert body["error"]["code"] == "SQL_ERROR"
        assert body["error"]["sqlstate"] == sqlstate


def test_acceptance_default_max_rows_truncation_and_script_edges(db_dir):
    service, client = start_service(
        db_dir, max_request_bytes=4096, max_rows=10, default_max_rows=3
    )
    try:
        sid = client.create_session()
        status, _, body = client.script(
            sid,
            "CREATE TABLE rows4 (id INT PRIMARY KEY);"
            "INSERT INTO rows4 VALUES (1),(2),(3),(4);",
            max_rows=1,
        )
        assert status == 200 and body["results"][1]["affected_rows"] == 4
        status, _, body = client.execute(sid, "SELECT id FROM rows4 ORDER BY id")
        assert status == 200
        assert body["rows"] == [[1], [2], [3]] and body["truncated"] is True
        status, _, body = client.execute(
            sid, "SELECT id FROM rows4 ORDER BY id", max_rows=4
        )
        assert body["rows"] == [[1], [2], [3], [4]] and body["truncated"] is False
        status, _, body = client.execute(
            sid, "SELECT id FROM rows4 ORDER BY id", max_rows=0
        )
        assert body["rows"] == [] and body["truncated"] is True
        status, _, body = client.execute(
            sid, "SELECT id FROM rows4 ORDER BY id", max_rows=11
        )
        assert status == 400 and body["error"]["code"] == "INVALID_REQUEST"
        status, _, body = client.execute(
            sid,
            "INSERT INTO rows4 VALUES (5),(6),(7) RETURNING id",
            max_rows=1,
        )
        assert status == 200
        assert body["rows"] == [[5]]
        assert body["affected_rows"] == 3 and body["truncated"] is True

        # Empty semicolons/comments do not count towards statement_index.
        status, _, body = client.script(
            sid,
            "; ; INSERT INTO rows4 VALUES (8);;;"
            "INSERT INTO rows4 VALUES (8); -- duplicate above\n"
            "INSERT INTO rows4 VALUES (9);",
        )
        assert status == 400
        assert body["error"]["sqlstate"] == "23505"
        assert body["error"]["statement_index"] == 1
        assert body["error"]["tx_state"] == "none"
        status, _, body = client.execute(sid, "SELECT count(*) FROM rows4")
        assert body["rows"] == [[8]]
        status, _, body = client.execute(sid, '; ; SELECT 1 AS "c$1" ;;')
        assert status == 200
        assert body["columns"][0]["name"] == "c$1" and body["rows"] == [[1]]
        status, _, body = client.script(sid, "-- $1 is only a comment\nSELECT '$2' AS s")
        assert status == 200 and body["results"][0]["rows"] == [["$2"]]
    finally:
        service.stop()


def test_acceptance_rollback_and_session_loss_survive_restart(db_dir):
    service, client = start_service(db_dir)
    try:
        sid = client.create_session()
        client.execute(sid, "CREATE TABLE persist (id INT PRIMARY KEY)")
        client.execute(sid, "START TRANSACTION")
        status, _, body = client.execute(sid, "INSERT INTO persist VALUES (1)")
        assert body["tx_state"] == "active"
        status, _, body = client.execute(sid, "ROLLBACK")
        assert body["tx_state"] == "none"
        status, _, body = client.execute(sid, "SELECT count(*) FROM persist")
        assert body["rows"] == [[0]]
        client.execute(sid, "INSERT INTO persist VALUES (2)")
    finally:
        service.stop()
    service2, client2 = start_service(db_dir)
    try:
        status, _, body = client2.execute(sid, "SELECT 1")
        assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
        sid2 = client2.create_session()
        status, _, body = client2.execute(sid2, "SELECT id FROM persist")
        assert body["rows"] == [[2]]
    finally:
        service2.stop()


def test_native_engine_terminal_close_invalidates_everyone(environment):
    service, client, _ = environment
    sid = client.create_session()
    other = client.create_session()
    # Simulate the native Engine entering its terminal closed state directly.
    service.gateway._engine.close()
    status, _, body = client.execute(sid, "SELECT 1")
    assert status == 500
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert body["error"]["tx_state"] is None
    assert body["error"]["sqlstate"] is None
    status, _, body = client.json("GET", "/api/v1/health")
    assert status == 503 and body["error"]["code"] == "SERVICE_UNAVAILABLE"
    for session in (sid, other):
        status, _, body = client.execute(session, "SELECT 1")
        assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
    status, _, body = client.json("POST", "/api/v1/sessions", {})
    assert status == 503 and body["error"]["code"] == "SERVICE_UNAVAILABLE"
