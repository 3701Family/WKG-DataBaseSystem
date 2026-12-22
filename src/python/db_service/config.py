"""Runtime configuration for the database service."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Union


@dataclass(frozen=True)
class Config:
    """Configuration values with the protocol defaults.

    ``host`` and ``port`` select the listening socket.  Request limits are
    exposed verbatim by ``GET /api/v1/health``.
    """

    host: str = "127.0.0.1"
    port: int = 12224
    data_dir: Union[str, Path] = "data"
    max_request_bytes: int = 1_048_576
    max_rows: int = 10_000
    default_max_rows: int = 1_000
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not self.host:
            raise ValueError("host must be a non-empty string")
        if isinstance(self.port, bool) or not isinstance(self.port, int):
            raise ValueError("port must be an integer")
        if not 0 <= self.port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        if not isinstance(self.data_dir, (str, Path)) or not str(self.data_dir):
            raise ValueError("data_dir must be a non-empty path")
        if (
            isinstance(self.max_request_bytes, bool)
            or not isinstance(self.max_request_bytes, int)
            or self.max_request_bytes <= 0
        ):
            raise ValueError("max_request_bytes must be a positive integer")
        for name in ("max_rows", "default_max_rows"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.default_max_rows > self.max_rows:
            raise ValueError("default_max_rows must not exceed max_rows")
        if not isinstance(self.log_level, str):
            raise ValueError("log_level must be a string")

    def limits_payload(self) -> dict:
        return {
            "max_request_bytes": self.max_request_bytes,
            "max_rows": self.max_rows,
            "default_max_rows": self.default_max_rows,
        }
