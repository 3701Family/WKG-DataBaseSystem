"""Thread-safe in-memory session table."""

from __future__ import annotations

import secrets
import threading

from db_service.session.session import Session


class SessionManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, Session] = {}

    def create(
        self,
        client_name: str | None,
        *,
        current_user: str | None = None,
        roles: list[str] | None = None,
        principal: object | None = None,
        authenticated: bool = False,
    ) -> Session:
        with self._lock:
            while True:
                session_id = "s_" + secrets.token_hex(16)
                if session_id not in self._sessions:
                    break
            session = Session(
                session_id=session_id,
                client_name=client_name,
                current_user=current_user,
                roles=list(roles or []),
                principal=principal,
                authenticated=authenticated,
            )
            self._sessions[session_id] = session
            return session

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            return self._sessions.get(session_id)

    def peek_tx_state(self, session_id: str | None) -> str | None:
        if session_id is None:
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            return None if session is None else session.tx_state.value

    def try_start(self, session_id: str) -> tuple[Session | None, str | None]:
        """Mark a session busy; return (session, None) or (None, reason)."""

        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None, "not_found"
            if session.busy:
                return None, "busy"
            session.busy = True
            return session, None

    def finish_request(self, session: Session) -> None:
        with self._lock:
            session.busy = False

    def remove(self, session: Session) -> None:
        with self._lock:
            if self._sessions.get(session.session_id) is session:
                del self._sessions[session.session_id]

    def invalidate_all(self) -> list[Session]:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            return sessions

    def snapshot(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    def count(self) -> int:
        with self._lock:
            return len(self._sessions)
