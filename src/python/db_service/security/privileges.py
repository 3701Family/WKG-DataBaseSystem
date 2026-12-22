"""Role membership, object privileges and grant-option checks for v2."""

from __future__ import annotations

from dataclasses import dataclass

from db_service.catalog.models import Catalog, GrantDef, RoleDef
from db_service.security.passwords import verify_password


@dataclass(frozen=True)
class Principal:
    name: str
    roles: frozenset[str]
    superuser: bool


def effective_roles(catalog: Catalog, username: str) -> frozenset[str]:
    seen: set[str] = set()
    stack = [username]
    while stack:
        role_name = stack.pop()
        if role_name in seen:
            continue
        role = catalog.roles.get(role_name)
        if role is None:
            continue
        seen.add(role_name)
        stack.extend(role.memberships)
    return frozenset(seen)


def principal_for(catalog: Catalog, username: str) -> Principal | None:
    role = catalog.roles.get(username)
    if role is None or not role.can_login or role.disabled:
        return None
    roles = effective_roles(catalog, username)
    superuser = any(
        catalog.roles[name].superuser
        for name in roles
        if name in catalog.roles
    )
    return Principal(name=username, roles=roles, superuser=superuser)


def principal_for_role(catalog: Catalog, role_name: str) -> Principal | None:
    role = catalog.roles.get(role_name)
    if role is None:
        return None
    roles = effective_roles(catalog, role_name)
    superuser = any(
        catalog.roles[name].superuser
        for name in roles
        if name in catalog.roles
    )
    return Principal(name=role_name, roles=roles, superuser=superuser)


def authenticate(catalog: Catalog, username: str, password: str) -> Principal | None:
    role = catalog.roles.get(username)
    if role is None or not role.can_login or role.disabled:
        return None
    if not verify_password(password, role.password_hash):
        return None
    return principal_for(catalog, username)


class PrivilegeChecker:
    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog

    def is_superuser(self, principal: Principal) -> bool:
        return principal.superuser

    def is_owner(self, principal: Principal, owner: str | None) -> bool:
        return principal.superuser or (owner is not None and owner in principal.roles)

    def has_privilege(
        self,
        principal: Principal | None,
        privilege: str,
        object_type: str,
        object_name: str,
        *,
        owner: str | None = None,
        grant_option: bool = False,
    ) -> bool:
        if principal is None:
            return False
        if principal.superuser:
            return True
        if owner in principal.roles:
            return True
        privilege = privilege.upper()
        object_type = object_type.lower()
        if object_type == "view":
            object_type = "table"
        for grant in self.catalog.grants:
            if (
                grant.grantee in principal.roles
                and grant.privilege.upper() == privilege
                and (grant.object_type.lower() == object_type)
                and grant.object_name == object_name
                and not grant.columns
            ):
                if not grant_option or grant.grant_option:
                    return True
        return False

    def can_grant(
        self,
        principal: Principal | None,
        privilege: str,
        object_type: str,
        object_name: str,
        *,
        owner: str | None = None,
    ) -> bool:
        return self.has_privilege(
            principal,
            privilege,
            object_type,
            object_name,
            owner=owner,
            grant_option=True,
        )

    def has_column_privilege(
        self,
        principal: Principal | None,
        privilege: str,
        object_type: str,
        object_name: str,
        column: str,
        *,
        owner: str | None = None,
    ) -> bool:
        if principal is None:
            return False
        if self.has_privilege(principal, privilege, object_type, object_name, owner=owner):
            return True
        if object_type.lower() == "view":
            object_type = "table"
        for grant in self.catalog.grants:
            if (
                grant.grantee in principal.roles
                and grant.privilege.upper() == privilege.upper()
                and grant.object_type.lower() == object_type.lower()
                and grant.object_name == object_name
                and column in grant.columns
            ):
                return True
        return False

    def has_any_column_privilege(
        self,
        principal: Principal | None,
        privilege: str,
        object_type: str,
        object_name: str,
        *,
        owner: str | None = None,
    ) -> bool:
        if principal is None:
            return False
        if self.has_privilege(principal, privilege, object_type, object_name, owner=owner):
            return True
        if object_type.lower() == "view":
            object_type = "table"
        return any(
            grant.grantee in principal.roles
            and grant.privilege.upper() == privilege.upper()
            and grant.object_type.lower() == object_type.lower()
            and grant.object_name == object_name
            and bool(grant.columns)
            for grant in self.catalog.grants
        )
