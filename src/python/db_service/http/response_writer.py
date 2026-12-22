"""HTTP response serialization using the protocol's JSON media type."""

from __future__ import annotations

import json
from typing import Any, Mapping

_JSON_CONTENT_TYPE = "application/json; charset=utf-8"


def write_json(
    handler: Any,
    status: int,
    payload: Any,
    headers: Mapping[str, str] | None = None,
) -> None:
    body = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", _JSON_CONTENT_TYPE)
    handler.send_header("Content-Length", str(len(body)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def write_no_content(handler: Any) -> None:
    handler.send_response(204)
    handler.end_headers()
