from decimal import Decimal
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import db_hotpath
from db_hotpath import Engine, HotpathError


KEY = bytes(range(32))
OTHER_KEY = bytes(reversed(range(32)))
SECRET_TEXT = "TOP-SECRET-ALPHA-9f1c7e6b5a4d3c2b"
SECRET_BYTES = b"SECRET-BYTES-81e27d5a99f14b0c"
SECRET_DECIMAL = Decimal("9182736455.0123456789")


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def directory_bytes(directory):
    result = {}
    for path in sorted(Path(directory).rglob("*")):
        if path.is_file():
            result[str(path.relative_to(directory))] = path.read_bytes()
    return result


def child_environment():
    environment = os.environ.copy()
    module_directory = str(Path(db_hotpath.__file__).resolve().parent)
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        module_directory if not existing else module_directory + os.pathsep + existing
    )
    return environment


ENCRYPTED_COMMIT_CHILD = """
from db_hotpath import Engine
import sys
import time

engine = Engine.open(sys.argv[1], encryption_key=bytes.fromhex(sys.argv[2]))
engine.begin()
table = engine.open_table(1, ["INT", "TEXT"])
table.insert((2, "encrypted-committed"))
engine.commit()
print("COMMITTED", flush=True)
time.sleep(60)
"""


def test_encrypted_directory_state_machine_and_key_validation(db_dir):
    root = Path(db_dir)
    key_path = root / "encrypted"
    engine = Engine.open(str(key_path), encryption_key=KEY)
    assert engine.is_encrypted is True
    assert engine.recovery_status == "clean"
    engine.begin()
    engine.create_table(1, ["INT", "TEXT"]).insert((1, "v2"))
    engine.commit()
    engine.close()
    assert engine.is_encrypted is True
    engine = None

    assert (key_path / "hotpath.encryption").is_file()
    assert (key_path / "hotpath.wal").is_file()
    assert_error("ENCRYPTION_REQUIRED", Engine.open, str(key_path))
    assert_error(
        "WRONG_ENCRYPTION_KEY",
        Engine.open,
        str(key_path),
        encryption_key=OTHER_KEY,
    )
    # Failed opens must not modify any file and must release the lock.
    before = directory_bytes(key_path)
    assert_error(
        "WRONG_ENCRYPTION_KEY",
        Engine.open,
        str(key_path),
        encryption_key=OTHER_KEY,
    )
    assert directory_bytes(key_path) == before
    reopened = Engine.open(str(key_path), encryption_key=KEY)
    assert reopened.is_encrypted is True
    assert reopened.recovery_status == "clean"
    reopened.begin()
    assert reopened.open_table(1, ["INT", "TEXT"]).get(1) == (1, "v2")
    reopened.rollback()
    reopened.close()

    # A previously opened plaintext directory cannot be silently converted.
    plain = root / "plain"
    plain_engine = Engine.open(str(plain))
    plain_engine.begin()
    plain_engine.create_table(1, ["INT"]).insert((1,))
    plain_engine.commit()
    plain_engine.close()
    before = directory_bytes(plain)
    assert_error(
        "ENCRYPTION_STATE_MISMATCH",
        Engine.open,
        str(plain),
        encryption_key=KEY,
    )
    assert directory_bytes(plain) == before
    plain_again = Engine.open(str(plain))
    assert plain_again.is_encrypted is False
    plain_again.close()

    # Empty directory + key is the supported initialization path.
    empty = root / "empty"
    empty.mkdir()
    created = Engine.open(str(empty), encryption_key=KEY)
    assert created.is_encrypted is True
    created.close()

    # encryption_key is keyword-only and wrong shapes never create a directory.
    missing = root / "must-not-exist"
    with pytest.raises(TypeError):
        Engine.open(str(missing), KEY)
    for bad_key in (b"", b"x" * 31, b"x" * 33, bytearray(32), memoryview(KEY), "x" * 32, 1):
        assert_error(
            "INVALID_ARGUMENT",
            Engine.open,
            str(missing),
            encryption_key=bad_key,
        )
    assert not missing.exists()


def test_encrypted_at_rest_confidentiality_and_full_transaction_flow(db_dir):
    path = Path(db_dir) / "encrypted"
    engine = Engine.open(str(path), encryption_key=KEY)
    assert "storage_encryption" in db_hotpath.CAPABILITIES
    engine.begin()
    table = engine.create_table(1, ["INT", "TEXT", "DECIMAL", "BYTES"])
    index = engine.create_index(2, ["TEXT"], unique=True)
    row = (1, SECRET_TEXT, SECRET_DECIMAL, SECRET_BYTES)
    rid = table.insert(row)
    index.insert((SECRET_TEXT,), rid)
    engine.commit()

    engine.begin()
    assert table.insert((2, "ROLLBACK-SECRET-bda7093", Decimal("1.25"), b"rollback")) == 2
    engine.rollback()
    assert table.get(2) is None

    engine.close()
    assert engine.is_encrypted is True
    files = directory_bytes(path)
    assert "hotpath.snapshot" not in files
    assert all(not name.endswith(".tmp") for name in files)
    needles = [
        SECRET_TEXT.encode("utf-8"),
        SECRET_BYTES,
        b"ROLLBACK-SECRET-bda7093",
        b"91827364550123456789",
        KEY,
    ]
    for name, content in files.items():
        assert name != "hotpath.lock" or content == b""
        for needle in needles:
            assert needle not in content, (name, needle)

    assert_error("ENCRYPTION_REQUIRED", Engine.open, str(path))
    assert_error("WRONG_ENCRYPTION_KEY", Engine.open, str(path), encryption_key=OTHER_KEY)
    reopened = Engine.open(str(path), encryption_key=KEY)
    assert reopened.is_encrypted is True
    assert reopened.recovery_status == "clean"
    reopened.begin()
    reopened_table = reopened.open_table(1, ["INT", "TEXT", "DECIMAL", "BYTES"])
    assert reopened_table.get(rid) == row
    reopened_index = reopened.open_index(2, ["TEXT"], unique=True)
    assert reopened_index.lookup((SECRET_TEXT,)) == (rid,)
    reopened.rollback()
    reopened.close()


def test_same_plaintext_uses_fresh_nonces(db_dir):
    root = Path(db_dir)
    for name in ("a", "b"):
        engine = Engine.open(str(root / name), encryption_key=KEY)
        engine.begin()
        engine.create_table(1, ["INT", "TEXT"]).insert((7, "same plaintext"))
        engine.commit()
        engine.close()
    a = directory_bytes(root / "a")
    b = directory_bytes(root / "b")
    assert a["hotpath.encryption"] != b["hotpath.encryption"]
    assert a["hotpath.wal"] != b["hotpath.wal"]


def test_encrypted_wal_tamper_truncation_and_marker_tamper(db_dir):
    root = Path(db_dir)
    source = root / "source"
    engine = Engine.open(str(source), encryption_key=KEY)
    engine.begin()
    engine.create_table(1, ["INT", "TEXT"]).insert((1, SECRET_TEXT))
    engine.commit()
    engine.close()

    wal_variant = root / "wal_tamper"
    shutil.copytree(source, wal_variant)
    wal = wal_variant / "hotpath.wal"
    raw = bytearray(wal.read_bytes())
    raw[-1] ^= 0x5A
    wal.write_bytes(raw)
    corrupted = wal.read_bytes()
    assert_error("WRONG_ENCRYPTION_KEY", Engine.open, str(wal_variant), encryption_key=KEY)
    assert wal.read_bytes() == corrupted
    assert_error("WRONG_ENCRYPTION_KEY", Engine.open, str(wal_variant), encryption_key=KEY)

    # Truncating the trailing CLEAN frame is a torn tail; the committed DATA
    # frame remains authenticated and recoverable.
    tail_variant = root / "wal_torn"
    shutil.copytree(source, tail_variant)
    tail_wal = tail_variant / "hotpath.wal"
    tail_wal.write_bytes(tail_wal.read_bytes()[:-5])
    recovered = Engine.open(str(tail_variant), encryption_key=KEY)
    assert recovered.recovery_status == "recovered"
    assert recovered.open_table(1, ["INT", "TEXT"]).get(1) == (1, SECRET_TEXT)
    recovered.close()
    clean = Engine.open(str(tail_variant), encryption_key=KEY)
    assert clean.recovery_status == "clean"
    clean.close()

    marker_variant = root / "marker_tamper"
    shutil.copytree(source, marker_variant)
    marker = marker_variant / "hotpath.encryption"
    marker_bytes = bytearray(marker.read_bytes())
    marker_bytes[-1] ^= 0x01
    marker.write_bytes(marker_bytes)
    assert_error("WRONG_ENCRYPTION_KEY", Engine.open, str(marker_variant), encryption_key=KEY)
    marker.write_bytes(marker.read_bytes()[:20])
    assert_error("WRONG_ENCRYPTION_KEY", Engine.open, str(marker_variant), encryption_key=KEY)

    # WAL file-header structural damage is reported as recovery corruption.
    header_variant = root / "wal_header_tamper"
    shutil.copytree(source, header_variant)
    header_wal = header_variant / "hotpath.wal"
    broken = bytearray(header_wal.read_bytes())
    broken[0] ^= 0x01
    header_wal.write_bytes(broken)
    assert_error("INTERNAL_ERROR", Engine.open, str(header_variant), encryption_key=KEY)


def test_encrypted_commit_failure_still_terminal_and_recoverable(db_dir):
    path = Path(db_dir) / "encrypted"
    engine = Engine.open(str(path), encryption_key=KEY)
    engine.begin()
    table = engine.create_table(1, ["INT"])
    table.insert((1,))
    engine.commit()
    engine.close()

    engine = Engine.open(str(path), encryption_key=KEY)
    engine.begin()
    table = engine.open_table(1, ["INT"])
    table.insert((2,))
    wal = path / "hotpath.wal"
    backup = path / "hotpath.wal.backup"
    wal.rename(backup)
    wal.mkdir()
    error = assert_error("IO_ERROR", engine.commit)
    assert "commit failed" in error.message
    assert engine.is_closed is True
    assert engine.is_encrypted is True
    assert engine.in_transaction is False
    assert table.is_closed is True
    wal.rmdir()
    backup.rename(wal)

    reopened = Engine.open(str(path), encryption_key=KEY)
    assert reopened.recovery_status == "clean"
    reopened.begin()
    assert reopened.open_table(1, ["INT"]).scan() == ((1, (1,)),)
    reopened.rollback()
    reopened.close()


def test_encrypted_commit_survives_process_kill(db_dir):
    path = Path(db_dir) / "encrypted"
    engine = Engine.open(str(path), encryption_key=KEY)
    engine.begin()
    engine.create_table(1, ["INT", "TEXT"]).insert((1, "base"))
    engine.commit()
    engine.close()

    process = subprocess.Popen(
        [sys.executable, "-c", ENCRYPTED_COMMIT_CHILD, str(path), KEY.hex()],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_environment(),
    )
    line = process.stdout.readline().strip()
    if line != "COMMITTED":
        raise AssertionError((line, process.stderr.read()))
    process.kill()
    process.wait(timeout=15)

    recovered = Engine.open(str(path), encryption_key=KEY)
    assert recovered.is_encrypted is True
    assert recovered.recovery_status == "recovered"
    assert recovered.open_table(1, ["INT", "TEXT"]).scan() == (
        (1, (1, "base")),
        (2, (2, "encrypted-committed")),
    )
    recovered.close()
    for name, content in directory_bytes(path).items():
        assert b"encrypted-committed" not in content, name
    clean = Engine.open(str(path), encryption_key=KEY)
    assert clean.recovery_status == "clean"
    clean.close()
