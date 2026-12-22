import os
from pathlib import Path
import subprocess
import sys

import pytest

import db_hotpath
from db_hotpath import Engine, HotpathError


def test_api_v2_recovery_surface(db_dir):
    assert db_hotpath.API_VERSION == 2
    assert "crash_recovery" in db_hotpath.CAPABILITIES
    assert "checkpoint" in db_hotpath.CAPABILITIES
    engine = Engine.open(db_dir, encryption_key=None)
    assert engine.recovery_status == "clean"
    assert engine.is_encrypted is False
    engine.close()
    with pytest.raises(HotpathError) as caught:
        Engine.open(db_dir, encryption_key=b"\x00" * 32)
    assert caught.value.code == "INVALID_ARGUMENT"


def test_committed_rows_survive_abrupt_process_exit(db_dir):
    script = (
        "import os, sys, db_hotpath\n"
        "e = db_hotpath.Engine.open(sys.argv[1])\n"
        "e.begin()\n"
        "t = e.create_table(2, ['INT', 'TEXT'])\n"
        "t.insert_many([(1, 'committed'), (2, 'durable')])\n"
        "e.commit()\n"
        "os._exit(0)\n"
    )
    completed = subprocess.run([sys.executable, "-c", script, db_dir])
    assert completed.returncode == 0
    engine = Engine.open(db_dir)
    try:
        assert engine.recovery_status in ("clean", "recovered")
        table = engine.open_table(2, ["INT", "TEXT"])
        assert sorted(row for _rid, row in table.scan(limit=None)) == [
            (1, "committed"),
            (2, "durable"),
        ]
    finally:
        engine.close()


def test_uncommitted_rows_are_lost_on_abrupt_exit(db_dir):
    script = (
        "import os, sys, db_hotpath\n"
        "e = db_hotpath.Engine.open(sys.argv[1])\n"
        "e.begin()\n"
        "t = e.create_table(2, ['INT'])\n"
        "t.insert((1,))\n"
        "e.commit()\n"
        "e.begin()\n"
        "t.insert((99,))\n"
        "os._exit(0)\n"
    )
    completed = subprocess.run([sys.executable, "-c", script, db_dir])
    assert completed.returncode == 0
    engine = Engine.open(db_dir)
    try:
        table = engine.open_table(2, ["INT"])
        assert [row for _rid, row in table.scan(limit=None)] == [(1,)]
    finally:
        engine.close()


def test_stale_temporary_snapshot_is_discarded_as_recovered(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(2, ["INT"])
    table.insert((7,))
    engine.commit()
    engine.close()
    (Path(db_dir) / "hotpath.snapshot.tmp").write_bytes(b"torn-write")
    engine = Engine.open(db_dir)
    try:
        assert engine.recovery_status == "recovered"
        assert not (Path(db_dir) / "hotpath.snapshot.tmp").exists()
        table = engine.open_table(2, ["INT"])
        assert [row for _rid, row in table.scan(limit=None)] == [(7,)]
    finally:
        engine.close()


def test_checkpoint_requires_no_active_transaction(db_dir):
    engine = Engine.open(db_dir)
    try:
        engine.checkpoint()
        engine.begin()
        with pytest.raises(HotpathError) as caught:
            engine.checkpoint()
        assert caught.value.code == "TRANSACTION_ALREADY_ACTIVE"
        engine.rollback()
        engine.checkpoint()
    finally:
        engine.close()
