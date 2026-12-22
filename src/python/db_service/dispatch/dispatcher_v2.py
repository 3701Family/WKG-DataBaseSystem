"""HTTP protocol v2 dispatcher: authenticated sessions and capabilities."""

from __future__ import annotations

from typing import Any

from db_service.common.errors import AppError, ProtocolError
from db_service.dispatch.dispatcher import Dispatcher
from db_service.protocol import codes, schemas
from db_service.security.privileges import authenticate, principal_for, principal_for_role
from db_service.session.tx_state import TxState


class DispatcherV2(Dispatcher):
    def health(self) -> dict:
        if not self.state.is_ready:
            raise self.service_unavailable()
        return {
            "status": "ok",
            "protocol_version": codes.PROTOCOL_VERSION_V2,
            "recovery_status": self.service.recovery_status,
            "limits": self.config.limits_payload(),
            "capabilities": self.service.capabilities_payload(),
        }

    def create_session(self, body: Any) -> dict:
        if not self.state.is_ready:
            raise self.service_unavailable()
        try:
            payload = schemas.validate_create_session_v2(body)
        except ProtocolError as exc:
            raise self.invalid_request(exc.message) from None
        principal = authenticate(
            self.service.catalog, payload["username"], payload["password"]
        )
        if principal is None:
            raise AppError(
                code=codes.AUTH_FAILED,
                message="authentication failed",
                http_status=401,
                sqlstate="28P01",
                tx_state=None,
            )
        session = self.sessions.create(
            payload["client_name"],
            current_user=principal.name,
            roles=sorted(principal.roles),
            principal=principal,
            authenticated=True,
        )
        return {
            "session_id": session.session_id,
            "protocol_version": codes.PROTOCOL_VERSION_V2,
            "current_user": principal.name,
            "roles": sorted(principal.roles),
            "tx_state": session.tx_state.value,
        }

    def _begin_request(self, session_id: str):
        session, reason = super()._begin_request(session_id)
        if not session.authenticated or session.current_user is None:
            self._discard_invalid_session(session)
            raise AppError(
                code=codes.SESSION_NOT_FOUND,
                message="Session not found",
                http_status=404,
                tx_state=None,
            )
        refreshed = principal_for(self.service.catalog, session.current_user)
        if refreshed is None:
            self._discard_invalid_session(session)
            raise AppError(
                code=codes.SESSION_NOT_FOUND,
                message="Session not found",
                http_status=404,
                tx_state=None,
            )
        session.principal = refreshed
        if session.active_role is not None:
            role_principal = principal_for_role(self.service.catalog, session.active_role)
            if role_principal is None:
                self._discard_invalid_session(session)
                raise AppError(
                    code=codes.SESSION_NOT_FOUND,
                    message="Session not found",
                    http_status=404,
                    tx_state=None,
                )
            session.principal = role_principal
        session.roles = sorted(session.principal.roles)
        return session, reason

    def _discard_invalid_session(self, session: Any) -> None:
        try:
            if session.tx_state is not TxState.NONE:
                self.service.tx_manager.rollback_session(session)
        except Exception:
            try:
                self.service.handle_fatal("failed to roll back an invalidated session")
            except Exception:
                pass
        finally:
            self.sessions.remove(session)
            self.gate.release(session.session_id)
            self.sessions.finish_request(session)
