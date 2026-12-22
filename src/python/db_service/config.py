"""Runtime configuration for the database service."""

from __future__ import annotations

from dataclasses import dataclass, field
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
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: str | None = None
    enable_v1_legacy: bool = False
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    column_keys: dict[str, str] = field(default_factory=dict)
    storage_encryption_required: bool = False
    storage_encryption_key: str | None = None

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
        if (self.bootstrap_admin_username is None) != (
            self.bootstrap_admin_password is None
        ):
            raise ValueError(
                "bootstrap_admin_username and bootstrap_admin_password must be set together"
            )
        if self.bootstrap_admin_username is not None and not self.bootstrap_admin_username:
            raise ValueError("bootstrap_admin_username must not be empty")
        if self.bootstrap_admin_password is not None and not self.bootstrap_admin_password:
            raise ValueError("bootstrap_admin_password must not be empty")
        if (self.tls_cert_file is None) != (self.tls_key_file is None):
            raise ValueError("tls_cert_file and tls_key_file must be set together")
        if not isinstance(self.column_keys, dict):
            raise ValueError("column_keys must be a dict of name -> base64 key")
        if self.storage_encryption_key is not None and (
            not isinstance(self.storage_encryption_key, str)
            or not self.storage_encryption_key
        ):
            raise ValueError("storage_encryption_key must be a non-empty base64 string")

    def limits_payload(self) -> dict:
        return {
            "max_request_bytes": self.max_request_bytes,
            "max_rows": self.max_rows,
            "default_max_rows": self.default_max_rows,
        }
