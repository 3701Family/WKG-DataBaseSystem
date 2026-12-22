"""Request body limits, Content-Type validation and JSON parsing."""

from __future__ import annotations

import json
from typing import Any, BinaryIO, Mapping

from db_service.common.errors import AppError, ProtocolError
from db_service.protocol import codes


def is_chunked(headers: Mapping[str, str]) -> bool:
    value = headers.get("Transfer-Encoding")
    return bool(value and "chunked" in value.lower())


def declared_length(headers: Mapping[str, str]) -> int | None:
    value = headers.get("Content-Length")
    if value is None:
        return None
    try:
        length = int(value.strip(), 10)
    except (TypeError, ValueError):
        raise ProtocolError("invalid Content-Length header") from None
    if length < 0:
        raise ProtocolError("invalid Content-Length header")
    return length


def require_json_media_type(headers: Mapping[str, str]) -> None:
    raw = headers.get("Content-Type")
    if raw is None:
        raise AppError(
            code=codes.UNSUPPORTED_MEDIA_TYPE,
            message="Content-Type must be application/json",
            http_status=415,
            tx_state=None,
        )
    parts = [part.strip() for part in raw.split(";")]
    media_type = parts[0].lower()
    if media_type != "application/json":
        raise AppError(
            code=codes.UNSUPPORTED_MEDIA_TYPE,
            message="Content-Type must be application/json",
            http_status=415,
            tx_state=None,
        )
    for parameter in parts[1:]:
        if not parameter:
            continue
        if "=" not in parameter:
            continue
        name, value = parameter.split("=", 1)
        if name.strip().lower() == "charset":
            charset = value.strip().strip('"').lower()
            if charset not in ("utf-8", "utf8"):
                raise AppError(
                    code=codes.UNSUPPORTED_MEDIA_TYPE,
                    message="Content-Type charset must be utf-8",
                    http_status=415,
                    tx_state=None,
                )


def _too_large() -> AppError:
    return AppError(
        code=codes.REQUEST_TOO_LARGE,
        message="Request body exceeds the configured limit",
        http_status=413,
        tx_state=None,
    )


def read_request_body(
    rfile: BinaryIO, headers: Mapping[str, str], max_bytes: int
) -> bytes:
    if is_chunked(headers):
        chunks: list[bytes] = []
        total = 0
        while True:
            line = rfile.readline(65536)
            if not line:
                raise ProtocolError("incomplete chunked request body")
            size_text = line.split(b";", 1)[0].strip()
            try:
                size = int(size_text, 16)
            except (TypeError, ValueError):
                raise ProtocolError("invalid chunk size") from None
            if size < 0:
                raise ProtocolError("invalid chunk size")
            if size == 0:
                while True:
                    trailer = rfile.readline(65536)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            if total + size > max_bytes:
                raise _too_large()
            chunk = rfile.read(size)
            if len(chunk) != size:
                raise ProtocolError("incomplete chunked request body")
            chunks.append(chunk)
            total += size
            ending = rfile.read(2)
            if ending not in (b"\r\n", b"\n"):
                raise ProtocolError("malformed chunked request body")
        return b"".join(chunks)
    length = declared_length(headers)
    if length is None:
        return b""
    if length > max_bytes:
        raise _too_large()
    data = rfile.read(length)
    if len(data) != length:
        raise ProtocolError("request body ended early")
    return data


def parse_json_object(body: bytes) -> dict[str, Any]:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise ProtocolError("request body must be valid UTF-8") from None

    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant {value}")

    try:
        data = json.loads(text, parse_constant=reject_constant)
    except (ValueError, TypeError):
        raise ProtocolError("request body is not valid JSON") from None
    if not isinstance(data, dict):
        raise ProtocolError("request body must be a JSON object")
    return data
