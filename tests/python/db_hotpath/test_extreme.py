from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import struct

import pytest

from db_hotpath import Engine, HotpathError, SortField, sort_indices


KEY = bytes(range(32))
INT64_MAX = 2**63 - 1
INT64_MIN = -(2**63)


def open_engine(path, key):
    if key is None:
        return Engine.open(str(path))
    return Engine.open(str(path), encryption_key=key)


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def assert_rows_equal(actual, expected):
    assert len(actual) == len(expected)
    for lhs, rhs in zip(actual, expected):
        if isinstance(rhs, Decimal):
            assert isinstance(lhs, Decimal)
            assert lhs.as_tuple() == rhs.as_tuple()
        elif isinstance(rhs, bool):
            assert lhs is rhs
        else:
            assert lhs == rhs


def directory_bytes(directory):
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(Path(directory).rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "encrypted"])
def test_extreme_scalar_values_survive_commit_and_reopen(db_dir, key):
    path = Path(db_dir) / "db"
    types = [
        "INT",
        "DECIMAL",
        "TEXT",
        "BYTES",
        "DATE",
        "TIMESTAMP",
        "TIMESTAMP_NTZ",
        "BOOL",
    ]
    long_text = "LONG-UNICODE-秘密-" + "数据" * 20000 + "-END"
    long_bytes = b"BYTES-MARKER-" + bytes(range(256)) * 128 + b"-END"
    long_decimal = Decimal("9" * 80 + "." + "1234567890" * 8)
    plus8 = timezone(timedelta(hours=8))
    rows = [
        (
            INT64_MAX,
            long_decimal,
            long_text,
            long_bytes,
            date(9999, 12, 31),
            datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
            datetime(9999, 12, 31, 23, 59, 59, 999999),
            True,
        ),
        (
            INT64_MIN,
            Decimal("1E+999999999"),
            "",
            b"",
            date(1, 1, 1),
            datetime(1, 1, 1, tzinfo=timezone.utc),
            datetime(1, 1, 1),
            False,
        ),
        (
            0,
            Decimal("-0." + "0" * 500),
            None,
            None,
            None,
            None,
            None,
            None,
        ),
        (
            None,
            Decimal("1E-999999999"),
            "nul\0inside-中文😀",
            b"\x00" * 300,
            date(2000, 2, 29),
            datetime(2024, 1, 1, 8, 0, tzinfo=plus8),
            datetime(2024, 1, 1, 8, 0),
            True,
        ),
        (
            INT64_MAX - 1,
            Decimal("1." + "0" * 1000),
            "é" * 1000,
            bytes(range(256)),
            date(1970, 1, 1),
            datetime(2024, 1, 1, tzinfo=plus8),
            datetime(2024, 1, 1),
            False,
        ),
    ]

    engine = open_engine(path, key)
    engine.begin()
    table = engine.create_table(1, types)
    rids = table.insert_many(rows)
    assert rids == (1, 2, 3, 4, 5)
    engine.commit()
    engine.close()

    reverted = open_engine(path, key)
    assert reverted.recovery_status == "clean"
    assert reverted.is_encrypted is (key is not None)
    reverted.begin()
    table = reverted.open_table(1, types)
    for rid, expected in zip(rids, rows):
        assert_rows_equal(table.get(rid), expected)
    assert_rows_equal(table.get_many([5, 3, 1])[0], rows[4])
    reverted.rollback()
    reverted.close()

    if key is not None:
        files = directory_bytes(path)
        for content in files.values():
            assert b"LONG-UNICODE-" not in content
            assert b"BYTES-MARKER-" not in content
            assert b"nul\x00inside-" not in content
            assert key not in content


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "encrypted"])
def test_extreme_ids_and_one_megabyte_values_roundtrip(db_dir, key):
    path = Path(db_dir) / "db"
    max_id = INT64_MAX
    big_text = "LARGE-TEXT-START-" + "x" * 1_000_000 + "-LARGE-TEXT-END"
    big_bytes = b"LARGE-BYTES-START-" + bytes(range(256)) * 4096 + b"-LARGE-BYTES-END"
    row = (max_id, big_text, big_bytes)
    engine = open_engine(path, key)
    engine.begin()
    table = engine.create_table(max_id, ["INT", "TEXT", "BYTES"])
    index = engine.create_index(max_id, ["INT"], unique=True)
    rid = table.insert(row)
    index.insert((max_id,), INT64_MAX)
    engine.commit()
    engine.close()

    reopened = open_engine(path, key)
    assert reopened.recovery_status == "clean"
    assert reopened.list_table_ids() == (max_id,)
    assert reopened.list_index_ids() == (max_id,)
    reopened.begin()
    table = reopened.open_table(max_id, ["INT", "TEXT", "BYTES"])
    assert table.get(rid) == row
    index = reopened.open_index(max_id, ["INT"], unique=True)
    assert index.lookup((max_id,)) == (INT64_MAX,)
    assert index.range((max_id,), (max_id,), high_inclusive=True) == (INT64_MAX,)
    reopened.rollback()
    reopened.close()

    if key is not None:
        files = directory_bytes(path)
        for content in files.values():
            assert b"LARGE-TEXT-START-" not in content
            assert b"LARGE-BYTES-START-" not in content
            assert key not in content


def test_extreme_decimal_ordering_and_index_equivalence(db_dir):
    values = [
        Decimal("9" * 80 + "." + "1234567890" * 8),
        Decimal("1E+999999999"),
        Decimal("-1E-999999999"),
        Decimal("-0." + "0" * 1000),
        Decimal("1." + "0" * 1000),
        Decimal("-1E+999999999"),
        Decimal("1E-999999999"),
        Decimal("0"),
    ]
    assert sort_indices(
        [(value,) for value in values], [SortField()]
    ) == (5, 2, 3, 7, 6, 4, 0, 1)

    engine = Engine.open(str(Path(db_dir) / "db"), encryption_key=KEY)
    engine.begin()
    index = engine.create_index(1, ["DECIMAL"], unique=True)
    index.insert((Decimal("1E+999999999"),), 1)
    assert_error(
        "UNIQUE_VIOLATION",
        index.insert,
        (Decimal("10E+999999998"),),
        2,
    )
    assert index.lookup((Decimal("1E+999999999"),)) == (1,)
    index.insert((Decimal("-0." + "0" * 1000),), 3)
    assert_error("UNIQUE_VIOLATION", index.insert, (Decimal("0"),), 4)
    index.insert((Decimal("1." + "0" * 1000),), 5)
    assert_error("UNIQUE_VIOLATION", index.insert, (Decimal("1E+0"),), 6)
    assert index.lookup((Decimal("1.000"),)) == (5,)
    index.insert((Decimal("-1E-999999999"),), 7)
    assert index.range() == (7, 3, 5, 1)
    engine.commit()
    engine.close()

    reopened = Engine.open(str(Path(db_dir) / "db"), encryption_key=KEY)
    reopened.begin()
    index = reopened.open_index(1, ["DECIMAL"], unique=True)
    assert index.range() == (7, 3, 5, 1)
    assert index.lookup((Decimal("1E+999999999"),)) == (1,)
    reopened.rollback()
    reopened.close()


def wal_frame_spans(data):
    assert data[:8] == b"DBHPWAL1"
    assert len(data) >= 24
    offset = 24
    spans = []
    while offset < len(data):
        assert data[offset : offset + 8] == b"DBHPFRM1"
        payload_length = struct.unpack_from("<Q", data, offset + 24)[0]
        end = offset + 52 + payload_length + 16
        assert end <= len(data)
        spans.append((offset, end))
        offset = end
    return spans


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "encrypted"])
def test_every_truncation_point_of_a_clean_wal(db_dir, key):
    path = Path(db_dir) / "db"
    engine = open_engine(path, key)
    engine.begin()
    engine.create_table(1, ["INT", "TEXT"]).insert((1, "kept"))
    engine.commit()
    engine.close()

    wal = path / "hotpath.wal"
    original = wal.read_bytes()
    spans = wal_frame_spans(original)
    assert len(spans) == 2
    data_frame_end = spans[0][1]
    total = len(original)
    assert spans[1][1] == total

    for cut in range(total + 1):
        wal.write_bytes(original[:cut])
        if cut < 24:
            assert_error("INTERNAL_ERROR", open_engine, path, key)
            assert wal.read_bytes() == original[:cut]
            continue
        recovered = open_engine(path, key)
        if cut < data_frame_end:
            assert recovered.recovery_status == "clean"
            assert recovered.list_table_ids() == ()
        elif cut < total:
            assert recovered.recovery_status == "recovered"
            assert recovered.open_table(1, ["INT", "TEXT"]).get(1) == (1, "kept")
        else:
            assert recovered.recovery_status == "clean"
            assert recovered.open_table(1, ["INT", "TEXT"]).get(1) == (1, "kept")
        recovered.close()


def test_partial_wal_header_is_never_treated_as_a_new_database(db_dir):
    storage = Path(db_dir) / "storage"
    storage.mkdir()
    for prefix in (b"", b"D", b"DBHPWAL1", b"DBHPWAL1\x01\x00\x00\x00"):
        (storage / "hotpath.wal").write_bytes(prefix)
        before = (storage / "hotpath.wal").read_bytes()
        assert_error("INTERNAL_ERROR", Engine.open, str(storage))
        assert (storage / "hotpath.wal").read_bytes() == before

    # A crash while atomically preparing the first WAL header may leave only
    # the .init temp file; the final file is absent and recovery initializes it.
    (storage / "hotpath.wal").unlink()
    (storage / "hotpath.wal.init").write_bytes(b"partial-init")
    fresh = Engine.open(str(storage))
    assert fresh.recovery_status == "clean"
    fresh.close()
    assert not (storage / "hotpath.wal.init").exists()
    assert (storage / "hotpath.wal").read_bytes()[:8] == b"DBHPWAL1"
