"""Session transaction states used by the protocol."""

from __future__ import annotations

from enum import Enum


class TxState(str, Enum):
    NONE = "none"
    ACTIVE = "active"
    ABORTED = "aborted"
