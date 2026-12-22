"""Logical database execution ownership across HTTP requests.

The gate is deliberately only an ownership token: it is never a thread lock
held across requests.  Actual native calls are serialized separately by the
EngineGateway's short RLock.
"""

from __future__ import annotations

import threading


class ExecutionGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None

    def try_acquire(self, session_id: str) -> bool:
        with self._lock:
            if self._owner is None or self._owner == session_id:
                self._owner = session_id
                return True
            return False

    def release(self, session_id: str) -> None:
        with self._lock:
            if self._owner == session_id:
                self._owner = None

    def reset(self) -> None:
        with self._lock:
            self._owner = None

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner
