"""Route templates for the five protocol endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from db_service.common.errors import AppError
from db_service.protocol import codes


@dataclass(frozen=True)
class Route:
    name: str
    session_id: str | None
    allowed_methods: tuple[str, ...]
    version: int = 1


def _not_found() -> AppError:
    return AppError(
        code=codes.ROUTE_NOT_FOUND,
        message="Route not found",
        http_status=404,
        tx_state=None,
    )


def _method_not_allowed(allowed: tuple[str, ...]) -> AppError:
    return AppError(
        code=codes.METHOD_NOT_ALLOWED,
        message="Method not allowed",
        http_status=405,
        tx_state=None,
        headers={"Allow": ", ".join(allowed)},
    )


def resolve_route(method: str, raw_target: str, *, enable_v1: bool = True) -> Route:
    """Match a request target, raising the protocol's 404/405 JSON errors."""

    try:
        path = urlsplit(raw_target).path
    except Exception:
        raise _not_found() from None
    route: Route | None = None
    for prefix, version in (("/api/v2", 2), ("/api/v1", 1)):
        if version == 1 and not enable_v1:
            continue
        if path == f"{prefix}/health":
            route = Route("health", None, ("GET",), version)
            break
        if path == f"{prefix}/sessions":
            route = Route("create_session", None, ("POST",), version)
            break
        if path.startswith(f"{prefix}/sessions/"):
            remainder = path[len(f"{prefix}/sessions/") :]
            parts = remainder.split("/")
            if len(parts) == 1 and parts[0] != "":
                try:
                    session_id = unquote(parts[0], errors="strict")
                except UnicodeDecodeError:
                    raise _not_found() from None
                route = Route("delete_session", session_id, ("DELETE",), version)
                break
            if len(parts) == 2 and parts[0] != "" and parts[1] in ("execute", "script"):
                try:
                    session_id = unquote(parts[0], errors="strict")
                except UnicodeDecodeError:
                    raise _not_found() from None
                route = Route(parts[1], session_id, ("POST",), version)
                break
    if route is None:
        raise _not_found()
    if method not in route.allowed_methods:
        raise _method_not_allowed(route.allowed_methods)
    return route
