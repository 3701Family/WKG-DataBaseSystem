"""Validation of JSON request shapes.

This layer only checks protocol shape (types, unknown fields, numeric
ranges).  SQL binding and value conversion happen later in the SQL layer.
"""

from __future__ import annotations

from typing import Any

from db_service.common.errors import ProtocolError
from db_service.config import Config

_CREATE_FIELDS = {"client_name"}
_EXECUTE_FIELDS = {"sql", "params", "max_rows"}
_SCRIPT_FIELDS = {"sql", "max_rows"}


def _require_object(payload: Any, what: str = "request body") -> dict:
    if not isinstance(payload, dict):
        raise ProtocolError(f"{what} must be a JSON object")
    return payload


def _check_unknown(payload: dict, allowed: set[str]) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ProtocolError(f"unknown field(s): {', '.join(unknown)}")


def _require_sql(payload: dict) -> str:
    if "sql" not in payload:
        raise ProtocolError('field "sql" is required')
    sql = payload["sql"]
    if not isinstance(sql, str):
        raise ProtocolError('field "sql" must be a string')
    return sql


def _max_rows(payload: dict, config: Config) -> int:
    if "max_rows" not in payload:
        return config.default_max_rows
    value = payload["max_rows"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError('field "max_rows" must be an integer')
    if value < 0 or value > config.max_rows:
        raise ProtocolError(
            f'field "max_rows" must be between 0 and {config.max_rows}'
        )
    return value


def _params(payload: dict) -> list[Any]:
    if "params" not in payload:
        return []
    value = payload["params"]
    if not isinstance(value, list):
        raise ProtocolError('field "params" must be an array')
    for index, element in enumerate(value):
        if element is None or isinstance(element, (bool, int, float, str)):
            # JSON numbers decode to int/float; DECIMAL/INT context checks happen
            # during SQL binding, not here.
            continue
        raise ProtocolError(
            f'field "params"[{index}] must be a scalar JSON value'
        )
    return value


def validate_create_session(payload: Any) -> str | None:
    obj = _require_object(payload)
    _check_unknown(obj, _CREATE_FIELDS)
    if "client_name" not in obj:
        return None
    name = obj["client_name"]
    if not isinstance(name, str):
        raise ProtocolError('field "client_name" must be a string')
    if len(name) > 100:
        raise ProtocolError('field "client_name" must be at most 100 characters')
    return name


def validate_create_session_v2(payload: Any) -> dict[str, Any]:
    obj = _require_object(payload)
    _check_unknown(obj, {"username", "password", "client_name"})
    username = obj.get("username")
    if not isinstance(username, str) or not username:
        raise ProtocolError('field "username" must be a non-empty string')
    password = obj.get("password")
    if not isinstance(password, str) or not password:
        raise ProtocolError('field "password" must be a non-empty string')
    client_name = None
    if "client_name" in obj:
        client_name = obj["client_name"]
        if not isinstance(client_name, str):
            raise ProtocolError('field "client_name" must be a string')
        if len(client_name) > 100:
            raise ProtocolError('field "client_name" must be at most 100 characters')
    return {"username": username, "password": password, "client_name": client_name}


def validate_execute(payload: Any, config: Config) -> dict:
    obj = _require_object(payload)
    _check_unknown(obj, _EXECUTE_FIELDS)
    sql = _require_sql(obj)
    params = _params(obj)
    max_rows = _max_rows(obj, config)
    return {"sql": sql, "params": params, "max_rows": max_rows}


def validate_script(payload: Any, config: Config) -> dict:
    obj = _require_object(payload)
    _check_unknown(obj, _SCRIPT_FIELDS)
    sql = _require_sql(obj)
    max_rows = _max_rows(obj, config)
    return {"sql": sql, "max_rows": max_rows}
