"""One client session."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from db_service.session.tx_state import TxState


@dataclass
class Session:
    session_id: str
    client_name: str | None
    tx_state: TxState = TxState.NONE
    busy: bool = False
    catalog_snapshot: Any | None = None
    current_user: str | None = None
    roles: list[str] = field(default_factory=list)
    principal: Any | None = None
    search_path: list[str] = field(default_factory=lambda: ["public"])
    timezone: str = "UTC"
    statement_timeout_ms: int = 0
    read_only: bool = False
    savepoints: list[Any] = field(default_factory=list)
    currvals: dict[str, int] = field(default_factory=dict)
    authenticated: bool = False
    active_role: str | None = None

    @property
    def tx_state_value(self) -> str:
        return self.tx_state.value
