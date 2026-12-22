import os
from pathlib import Path
import struct
import subprocess
import sys
import time

import pytest

import db_hotpath
from db_hotpath import Engine, HotpathError


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def child_environment():
    environment = os.environ.copy()
    module_directory = str(Path(db_hotpath.__file__).resolve().parent)
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        module_directory if not existing else module_directory + os.pathsep + existing
    )
    return environment


COMMIT_CHILD = """
from db_hotpath import Engine
import sys
import time

engine = Engine.open(sys.argv[1])
engine.begin()
table = engine.open_table(1, ["INT", "TEXT"])
table.insert((2, "committed"))
engine.commit()
print("COMMITTED", flush=True)
time.sleep(60)
"""

UNCOMMITTED_CHILD = """
from db_hotpath import Engine
import sys
import time

engine = Engine.open(sys.argv[1])
engine.begin()
table = engine.open_table(1, ["INT", "TEXT"])
table.insert((3, "uncommitted"))
print("READY", flush=True)
time.sleep(60)
"""

COMMIT_LOOP_CHILD = """
from db_hotpath import Engine
import sys

engine = Engine.open(sys.argv[1])
number = int(sys.argv[2])
print("READY", flush=True)
while True:
    engine.begin()
    table = engine.open_table(1, ["INT", "TEXT"])
    table.insert((number, "commit-loop-" + str(number) + "-" + "z" * 80))
    engine.commit()
    number += 1
"""


def _wait_for_marker(process, marker):
    line = process.stdout.readline().strip()
    if line != marker:
        stderr = process.stderr.read()
        raise AssertionError((line, stderr))


def _kill(process):
    process.kill()
    process.wait(timeout=15)


def test_api_v2_capabilities_and_clean_recovery_status(db_dir):
    assert db_hotpath.API_VERSION == 2
    assert isinstance(db_hotpath.CAPABILITIES, tuple)
    assert "crash_recovery" in db_hotpath.CAPABILITIES
    assert "storage_encryption" in db_hotpath.CAPABILITIES
    assert "checkpoint" not in db_hotpath.CAPABILITIES
    assert not hasattr(Engine, "checkpoint")

    engine = Engine.open(db_dir)
    assert engine.recovery_status == "clean"
    assert engine.is_encrypted is False
    engine.begin()
    engine.create_table(1, ["INT"]).insert((1,))
    engine.commit()
    assert engine.recovery_status == "clean"
    engine.close()
    assert engine.recovery_status == "clean"
    assert engine.is_encrypted is False

    reopened = Engine.open(db_dir)
    assert reopened.recovery_status == "clean"
    reopened.begin()
    assert reopened.open_table(1, ["INT"]).get(1) == (1,)
    reopened.rollback()
    reopened.close()

    # Invalid key shapes are rejected before the directory is created/touched.
    missing = Path(db_dir) / "must-not-exist"
    for bad_key in (b"short", b"k" * 33, bytearray(32), "k" * 32, 123):
        assert_error(
            "INVALID_ARGUMENT",
            Engine.open,
            str(missing),
            encryption_key=bad_key,
        )
    assert not missing.exists()


def test_commit_survives_process_kill_and_uncommitted_does_not(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT", "TEXT"])
    assert table.insert_many([(1, "base")]) == (1,)
    engine.commit()
    engine.close()

    committed = subprocess.Popen(
        [sys.executable, "-c", COMMIT_CHILD, db_dir],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_environment(),
    )
    _wait_for_marker(committed, "COMMITTED")
    _kill(committed)

    recovered = Engine.open(db_dir)
    assert recovered.recovery_status == "recovered"
    assert recovered.open_table(1, ["INT", "TEXT"]).scan() == (
        (1, (1, "base")),
        (2, (2, "committed")),
    )
    recovered.close()

    clean = Engine.open(db_dir)
    assert clean.recovery_status == "clean"
    assert clean.open_table(1, ["INT", "TEXT"]).get(2) == (2, "committed")
    clean.close()

    uncommitted = subprocess.Popen(
        [sys.executable, "-c", UNCOMMITTED_CHILD, db_dir],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_environment(),
    )
    _wait_for_marker(uncommitted, "READY")
    _kill(uncommitted)

    after_kill = Engine.open(db_dir)
    assert after_kill.recovery_status == "clean"
    assert after_kill.open_table(1, ["INT", "TEXT"]).get(3) is None
    assert after_kill.open_table(1, ["INT", "TEXT"]).count() == 2
    after_kill.close()


def test_kill_during_commit_loop_keeps_a_contiguous_committed_prefix(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT", "TEXT"])
    table.insert_many([(i, "base-" + "x" * 80) for i in range(1500)])
    engine.commit()
    engine.close()

    last_committed = 0
    for delay in (0.004, 0.02, 0.04):
        process = subprocess.Popen(
            [sys.executable, "-c", COMMIT_LOOP_CHILD, db_dir, str(last_committed + 1)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_environment(),
        )
        _wait_for_marker(process, "READY")
        time.sleep(delay)
        _kill(process)
        recovered = Engine.open(db_dir)
        rows = recovered.open_table(1, ["INT", "TEXT"]).scan()
        recovered.close()
        assert len(rows) >= 1500
        committed = [row[1][0] for row in rows[1500:]]
        assert committed == list(range(1, len(committed) + 1))
        assert len(committed) >= last_committed
        last_committed = len(committed)


def test_wal_tail_truncation_corruption_and_partial_header(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT", "TEXT"])
    table.insert((1, "kept"))
    engine.commit()
    engine.close()
    wal = Path(db_dir) / "hotpath.wal"
    clean_wal = wal.read_bytes()

    # Truncation inside a trailing frame is a torn tail and can be discarded.
    wal.write_bytes(clean_wal[:-5])
    recovered = Engine.open(db_dir)
    assert recovered.recovery_status == "recovered"
    assert recovered.open_table(1, ["INT", "TEXT"]).scan() == ((1, (1, "kept")),)
    recovered.close()
    clean_after_recovery = wal.read_bytes()

    # A complete frame with a damaged checksum is corruption, not a torn tail.
    corrupted = bytearray(clean_after_recovery)
    corrupted[-1] ^= 0x5A
    wal.write_bytes(corrupted)
    snapshot_bytes = wal.read_bytes()
    assert_error("INTERNAL_ERROR", Engine.open, db_dir)
    assert wal.read_bytes() == snapshot_bytes
    # The failed open released its directory lock.
    assert_error("INTERNAL_ERROR", Engine.open, db_dir)
    assert wal.read_bytes() == snapshot_bytes

    # Damage in the WAL file header is also a recovery failure.
    bad_header = bytearray(clean_after_recovery)
    bad_header[0] ^= 0x01
    wal.write_bytes(bad_header)
    assert_error("INTERNAL_ERROR", Engine.open, db_dir)
    wal.write_bytes(clean_after_recovery)
    again = Engine.open(db_dir)
    assert again.recovery_status == "clean"
    assert again.open_table(1, ["INT", "TEXT"]).get(1) == (1, "kept")
    again.close()

    # An existing short WAL is corruption, not a fresh database.
    partial = Path(db_dir) / "partial_header"
    partial.mkdir()
    (partial / "hotpath.wal").write_bytes(b"DBHP")
    assert_error("INTERNAL_ERROR", Engine.open, str(partial))
    assert (partial / "hotpath.wal").read_bytes() == b"DBHP"
    (partial / "hotpath.wal").unlink()
    fresh = Engine.open(str(partial))
    assert fresh.recovery_status == "clean"
    assert fresh.list_table_ids() == ()
    assert (partial / "hotpath.wal").stat().st_size >= 24
    fresh.close()


def read_plaintext_wal_frames(path):
    data = Path(path).read_bytes()
    assert data[:8] == b"DBHPWAL1"
    offset = 24
    frames = []
    while offset < len(data):
        header = data[offset : offset + 52]
        assert header[:8] == b"DBHPFRM1"
        kind = header[12]
        sequence = struct.unpack_from("<Q", header, 16)[0]
        payload_length = struct.unpack_from("<Q", header, 24)[0]
        payload = data[offset + 52 : offset + 52 + payload_length]
        frames.append((kind, sequence, payload))
        offset += 52 + payload_length + 16
    assert offset == len(data)
    return frames


def test_legacy_plaintext_snapshot_is_still_readable_and_wal_wins(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT", "TEXT"])
    table.insert((1, "legacy"))
    engine.commit()
    engine.close()

    wal = Path(db_dir) / "hotpath.wal"
    frames = read_plaintext_wal_frames(wal)
    payloads = [payload for kind, _, payload in frames if kind == 1]
    assert payloads
    legacy_payload = payloads[-1]
    wal.unlink()
    snapshot = Path(db_dir) / "hotpath.snapshot"
    snapshot.write_bytes(legacy_payload)

    migrated = Engine.open(db_dir)
    assert migrated.recovery_status == "clean"
    assert migrated.open_table(1, ["INT", "TEXT"]).scan() == ((1, (1, "legacy")),)
    migrated.close()
    assert wal.exists()

    migrated = Engine.open(db_dir)
    migrated.begin()
    migrated.open_table(1, ["INT", "TEXT"]).insert((2, "after-migration"))
    migrated.commit()
    migrated.close()
    # The old snapshot stays stale; WAL is authoritative for later commits.
    assert snapshot.read_bytes() == legacy_payload
    reopened = Engine.open(db_dir)
    assert reopened.recovery_status == "clean"
    assert reopened.open_table(1, ["INT", "TEXT"]).scan() == (
        (1, (1, "legacy")),
        (2, (2, "after-migration")),
    )
    reopened.close()
