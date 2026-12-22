from __future__ import annotations

import pytest

from db_service.config import Config
from db_service.service_state import Phase, ServiceState


def test_config_defaults_and_limits():
    cfg = Config()
    assert cfg.port == 8000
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
