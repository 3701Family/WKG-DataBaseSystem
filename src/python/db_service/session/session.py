"""One client session."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from db_service.session.tx_state import TxState


@dataclass
class Session:
    session_id: str
    client_name: str | None
    tx_state: TxState = TxState.NONE
    busy: bool = False
    catalog_snapshot: Any | None = None

    @property
    def tx_state_value(self) -> str:
        return self.tx_state.value
