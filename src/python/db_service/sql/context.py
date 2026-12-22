"""Per-statement execution context shared by binder and executor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from db_service.security.column_crypto import ColumnKeyProvider
from db_service.security.privileges import Principal


@dataclass
class ExecutionContext:
    principal: Principal | None = None
    search_path: tuple[str, ...] = ("public",)
    timezone: str = "UTC"
    statement_timeout_ms: int = 0
    read_only: bool = False
    column_keys: ColumnKeyProvider | None = None
    now: Any = None
    function_depth: int = 0
    trigger_depth: int = 0
    savepoints_active: bool = False
    statement_started: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)
