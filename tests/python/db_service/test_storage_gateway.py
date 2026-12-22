from __future__ import annotations

import os

import pytest

from db_service.common.errors import FatalStorageError, SqlError
from db_service.storage.engine_gateway import EngineGateway


def test_gateway_crud_and_errors(db_dir):
    path = os.path.join(db_dir, "data")
    gateway = EngineGateway.open(path)
    try:
        gateway.begin()
        gateway.create_table(1, ("INT", "TEXT"))
        gateway.commit()
        with pytest.raises(SqlError) as excinfo:
            gateway.table_insert(1, ("INT", "TEXT"), (1, "outside-tx"))
        assert excinfo.value.sqlstate == "25P01"

        gateway.begin()
        rid1 = gateway.table_insert(1, ("INT", "TEXT"), (1, "a"))
        rid2 = gateway.table_insert(1, ("INT", "TEXT"), (2, None))
        assert rid1 < rid2
        gateway.commit()

        rows = gateway.table_scan(1, ("INT", "TEXT"))
        assert rows == ((rid1, (1, "a")), (rid2, (2, None)))
        assert gateway.table_get_many(1, ("INT", "TEXT"), [rid2, 999, rid1]) == (
            (2, None),
            None,
            (1, "a"),
        )

        gateway.begin()
        gateway.create_index(1, ("TEXT",), True)
        gateway.index_insert(1, ("TEXT",), True, ("a",), rid1)
        with pytest.raises(SqlError) as excinfo:
            gateway.index_insert(1, ("TEXT",), True, ("a",), rid2)
        assert excinfo.value.sqlstate == "23505"
        gateway.commit()
        assert gateway.index_lookup(1, ("TEXT",), True, ("a",)) == (rid1,)

        assert gateway.sort_indices([(2,), (1,), (None,)], [(False, None)]) == (1, 0, 2)
    finally:
        gateway.close()
    assert gateway.is_terminal_closed


def test_gateway_probe_and_fatal_close(db_dir):
    gateway = EngineGateway.open(os.path.join(db_dir, "data"))
    assert gateway.probe_table(1, ("TEXT",)) == "not_found"
    gateway.begin()
    gateway.create_table(1, ("TEXT", "TEXT"))
    gateway.commit()
    assert gateway.probe_table(1, ("TEXT", "TEXT")) == "ok"
    assert gateway.probe_table(1, ("TEXT",)) == "mismatch"
    gateway.close()
    with pytest.raises(FatalStorageError):
        gateway.table_count(1, ("TEXT", "TEXT"))
