"""Thin stdlib HTTP client for the WKG database JSON protocol."""

from __future__ import annotations

import http.client
import json
from typing import Any
from urllib.parse import quote


class CliError(Exception):
    pass


class TransportError(CliError):
    """Connection failed before a protocol response was available."""


class ResponseError(CliError):
    """The peer did not return the expected JSON protocol body."""


class HttpError(CliError):
    """A non-2xx protocol response with the standard error object."""

    def __init__(self, status: int, error: dict[str, Any]) -> None:
        super().__init__(str(error.get("message") or f"HTTP {status}"))
        self.status = status
        self.error = error

    @property
    def code(self) -> str | None:
        value = self.error.get("code")
        return value if isinstance(value, str) else None

    @property
    def tx_state(self) -> str | None:
        value = self.error.get("tx_state")
        return value if isinstance(value, str) else None


class QueryClient:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 12224,
        *,
        timeout: float | None = None,
        protocol_version: int = 1,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.base_url = f"http://{host}:{port}"
        if protocol_version not in (1, 2):
            raise ValueError("protocol_version must be 1 or 2")
        self.protocol_version = protocol_version
        self.username = username
        self.password = password
        self.base_path = "/api/v2" if protocol_version == 2 else "/api/v1"

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        body: bytes | None = None
        headers = {
            "Accept": "application/json",
            "Connection": "close",
        }
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection(
            self.host, self.port, timeout=self.timeout
        )
        try:
            connection.request(
                method, self.base_path + path, body=body, headers=headers
            )
            response = connection.getresponse()
            status = response.status
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(str(exc) or type(exc).__name__) from exc
        finally:
            try:
                connection.close()
            except OSError:
                pass

        if status == 204:
            if method == "DELETE":
                return None
        if not raw:
            raise ResponseError(f"empty response body (HTTP {status})")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ResponseError(
                f"response is not valid JSON (HTTP {status})"
            ) from exc
        if status < 200 or status >= 300:
            error = decoded.get("error") if isinstance(decoded, dict) else None
            if isinstance(error, dict):
                raise HttpError(status, error)
            raise ResponseError(f"unexpected error response (HTTP {status})")
        if not isinstance(decoded, dict):
            raise ResponseError("response body is not a JSON object")
        return decoded

    def health(self) -> dict:
        return self._request("GET", "/health")

    def create_session(self, client_name: str | None = "wkgdb-cli") -> str:
        payload: dict[str, Any] = {}
        if self.protocol_version == 2:
            if not self.username or self.password is None:
                raise CliError("protocol v2 requires username and password")
            payload["username"] = self.username
            payload["password"] = self.password
        if client_name is not None:
            payload["client_name"] = client_name
        data = self._request("POST", "/sessions", payload)
        session_id = data.get("session_id") if isinstance(data, dict) else None
        if not isinstance(session_id, str):
            raise ResponseError("session response has no session_id")
        return session_id

    def execute(
        self,
        session_id: str,
        sql: str,
        *,
        params: list[Any] | None = None,
        max_rows: int | None = None,
    ) -> dict:
        payload: dict[str, Any] = {"sql": sql}
        if params is not None:
            payload["params"] = params
        if max_rows is not None:
            payload["max_rows"] = max_rows
        return self._request(
            "POST",
            f"/sessions/{quote(session_id, safe='')}/execute",
            payload,
        )

    def script(
        self,
        session_id: str,
        sql: str,
        *,
        max_rows: int | None = None,
    ) -> dict:
        payload: dict[str, Any] = {"sql": sql}
        if max_rows is not None:
            payload["max_rows"] = max_rows
        return self._request(
            "POST",
            f"/sessions/{quote(session_id, safe='')}/script",
            payload,
        )

    def delete_session(self, session_id: str) -> None:
        self._request(
            "DELETE",
            f"/sessions/{quote(session_id, safe='')}",
        )
