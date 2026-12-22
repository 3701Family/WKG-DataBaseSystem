"""Lifecycle state shared by the service, dispatcher and HTTP layer."""

from __future__ import annotations

import threading
from enum import Enum


class Phase(str, Enum):
    STARTING = "starting"
    READY = "ready"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class ServiceState:
    """Thread-safe readiness/failure state.

    Only ``READY`` serves SQL and reports healthy.  A fatal storage failure
    moves the service to ``FAILED``; it never becomes ready again on the same
    Engine instance.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._phase = Phase.STARTING
        self._reason: str | None = None

    @property
    def phase(self) -> Phase:
        with self._lock:
            return self._phase

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._phase is Phase.READY

    @property
    def is_terminal(self) -> bool:
        with self._lock:
            return self._phase in (Phase.FAILED, Phase.STOPPED)

    @property
    def failure_reason(self) -> str | None:
        with self._lock:
            return self._reason

    def mark_ready(self) -> None:
        with self._lock:
            if self._phase is Phase.STARTING:
                self._phase = Phase.READY
                self._reason = None

    def begin_stopping(self) -> None:
        with self._lock:
            if self._phase is Phase.READY:
                self._phase = Phase.STOPPING

    def mark_stopped(self) -> None:
        with self._lock:
            if self._phase is not Phase.FAILED:
                self._phase = Phase.STOPPED

    def mark_failed(self, reason: str = "internal storage failure") -> None:
        with self._lock:
            self._phase = Phase.FAILED
            self._reason = reason
