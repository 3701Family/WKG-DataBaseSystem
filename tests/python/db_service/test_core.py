from __future__ import annotations

import os

import pytest

from db_service.config import Config
from db_service.service_state import Phase, ServiceState
from db_service.__main__ import _default_data_dir


def test_config_defaults_and_limits():
    cfg = Config()
    assert cfg.port == 12224
    assert cfg.limits_payload() == {
        "max_request_bytes": 1_048_576,
        "max_rows": 10_000,
        "default_max_rows": 1_000,
    }
    with pytest.raises(ValueError):
        Config(default_max_rows=10001)


def test_service_state_terminal_failure():
    state = ServiceState()
    assert not state.is_ready
    state.mark_ready()
    assert state.is_ready
    state.mark_failed("boom")
    assert state.phase is Phase.FAILED
    assert not state.is_ready
    assert state.is_terminal
    state.mark_ready()
    assert not state.is_ready


def test_frozen_default_data_dir_uses_localappdata(monkeypatch, tmp_path):
    assert _default_data_dir("data") == "data"
    monkeypatch.setattr("db_service.__main__.sys.frozen", True, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = _default_data_dir("data")
    assert path == str(tmp_path / "WKG-DataBaseSystem" / "data")
    monkeypatch.delenv("LOCALAPPDATA")
    assert _default_data_dir("data") == os.path.join(
        os.path.expanduser("~"), ".wkg-database", "data"
    )
