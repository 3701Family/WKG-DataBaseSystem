"""Bootstrap administration and login-user helpers for v2."""

from __future__ import annotations

import logging

from db_service.catalog.bootstrap import persist_catalog
from db_service.catalog.models import Catalog, RoleDef
from db_service.common.errors import ConsistencyError
from db_service.security.passwords import hash_password
from db_service.storage.engine_gateway import EngineGateway

_logger = logging.getLogger("db_service.security")


def has_login_user(catalog: Catalog) -> bool:
    return any(role.can_login for role in catalog.roles.values())


def ensure_bootstrap_admin(
    catalog: Catalog,
    gateway: EngineGateway,
    username: str | None,
    password: str | None,
) -> bool:
    """Create the operator-supplied initial administrator once.

    Existing accounts are never overwritten.  If no login user exists and no
    bootstrap credentials were supplied, the service must not become ready.
    """

    if username is None or password is None:
        if not has_login_user(catalog):
            raise ConsistencyError(
                "no login user exists; start with --bootstrap-admin and "
                "--bootstrap-admin-password (or WKGDB_BOOTSTRAP_ADMIN / "
                "WKGDB_BOOTSTRAP_ADMIN_PASSWORD) to initialize the administrator"
            )
        return False
    existing = catalog.roles.get(username)
    if existing is not None:
        if not existing.can_login:
            raise ConsistencyError(
                f"bootstrap admin name {username!r} already exists as a non-login role"
            )
        return False
    new_catalog = catalog.clone()
    new_catalog.roles[username] = RoleDef(
        name=username,
        can_login=True,
        password_hash=hash_password(password),
        memberships=["wkg_admin"],
    )
    gateway.begin()
    try:
        persist_catalog(gateway, new_catalog)
        gateway.commit()
    except BaseException:
        try:
            if gateway.in_transaction:
                gateway.rollback()
        except Exception:
            _logger.exception("failed to roll back bootstrap admin creation")
        finally:
            try:
                gateway.invalidate_handles()
            except Exception:
                pass
        raise
    catalog.replace(new_catalog)
    _logger.info("created bootstrap administrator %r", username)
    return True
