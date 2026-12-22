from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from db_hotpath import Engine, HotpathError


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def hide_wal(directory):
    """Move the WAL away and put a directory in its place to fail the append."""
    wal = Path(directory) / "hotpath.wal"
    backup = Path(directory) / "hotpath.wal.backup"
    wal.rename(backup)
    blocker = Path(directory) / "hotpath.wal"
    blocker.mkdir()
    return backup, blocker


def restore_wal(backup, blocker):
    if blocker.exists():
        blocker.rmdir()
    backup.rename(Path(backup).parent / "hotpath.wal")


def open_engine(directory):
    return Engine.open(directory)


def empty_transaction(engine):
    engine.begin()
    return engine


def test_engine_lifecycle_and_directory_exclusivity(db_dir):
    directory = Path(db_dir)
    engine = open_engine(str(directory))
    assert directory.is_dir()
    assert engine.is_closed is False
    assert engine.in_transaction is False

    assert_error("DATA_DIR_IN_USE", Engine.open, str(directory))
    assert_error("DATA_DIR_IN_USE", Engine.open, str(directory / "."))

    second = engine
    second.begin()
    assert second.in_transaction is True
    assert_error("TRANSACTION_ALREADY_ACTIVE", second.begin)
    assert second.in_transaction is True
    table = second.create_table(3, ["INT"])
    assert table.insert((7,)) == 1

    # Normal close rolls back an active transaction and invalidates handles.
    second.close()
    assert second.is_closed is True
    assert second.in_transaction is False
    assert table.is_closed is True
    second.close()
    assert second.is_closed is True

    assert_error("CLOSED", second.begin)
    assert_error("CLOSED", second.commit)
    assert_error("CLOSED", second.rollback)
    assert_error("CLOSED", second.create_table, 1, ["INT"])
    assert_error("CLOSED", second.list_table_ids)
    assert_error("CLOSED", table.get, 1)
    assert_error("CLOSED", table.insert, (1,))

    reopened = Engine.open(str(directory))
    assert reopened.list_table_ids() == ()
    reopened.close()
    reopened.close()
    assert reopened.is_closed is True

    # A third open proves the directory lock was released.
    third = Engine.open(str(directory))
    third.close()


def test_commit_rollback_and_reopen_persistence(db_dir):
    engine = Engine.open(db_dir)
    assert_error("NO_ACTIVE_TRANSACTION", engine.commit)
    assert_error("NO_ACTIVE_TRANSACTION", engine.rollback)
    assert_error("NO_ACTIVE_TRANSACTION", engine.create_table, 5, ["INT", "TEXT"])
    assert_error("NO_ACTIVE_TRANSACTION", engine.drop_table, 5)

    engine.begin()
    table = engine.create_table(5, ["INT", "TEXT"])
    assert engine.list_table_ids() == (5,)
    assert_error("ALREADY_EXISTS", engine.create_table, 5, ["INT", "TEXT"])
    rids = table.insert_many([(1, "a"), (2, "b"), (3, None)])
    assert rids == (1, 2, 3)
    engine.commit()
    assert engine.in_transaction is False
    assert table.is_closed is False

    # Uncommitted update and delete are visible inside the transaction.
    engine.begin()
    assert table.update(2, (20, "changed")) is True
    assert table.delete(1) is True
    assert table.get(1) is None
    assert table.get(2) == (20, "changed")
    assert table.scan() == ((2, (20, "changed")), (3, (3, None)))
    engine.rollback()
    assert engine.in_transaction is False
    assert table.scan() == ((1, (1, "a")), (2, (2, "b")), (3, (3, None)))

    # Dropped/new objects are restored or removed according to the rollback.
    engine.begin()
    old = table
    engine.drop_table(5)
    assert old.is_closed is True
    assert engine.list_table_ids() == ()
    engine.rollback()
    assert old.is_closed is True
    assert engine.list_table_ids() == (5,)
    restored = engine.open_table(5, ["INT", "TEXT"])
    assert restored.scan() == ((1, (1, "a")), (2, (2, "b")), (3, (3, None)))

    engine.begin()
    created = engine.create_table(9, ["BOOL"])
    created.insert((True,))
    assert engine.list_table_ids() == (5, 9)
    engine.rollback()
    assert created.is_closed is True
    assert engine.list_table_ids() == (5,)

    engine.begin()
    restored.insert((4, "after reopen"))
    engine.commit()
    restored.close()
    engine.close()

    again = Engine.open(db_dir)
    assert again.list_table_ids() == (5,)
    again.begin()
    reopened = again.open_table(5, ["INT", "TEXT"])
    assert reopened.scan() == (
        (1, (1, "a")),
        (2, (2, "b")),
        (3, (3, None)),
        (4, (4, "after reopen")),
    )
    again.rollback()
    reopened.close()
    again.close()


def test_rid_stability_scan_paging_and_batch_semantics(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT"])
    assert table.insert_many([]) == ()
    assert table.insert_many([(i,) for i in range(6)]) == (1, 2, 3, 4, 5, 6)
    assert table.insert((99,)) == 7
    assert table.count() == 7
    assert table.scan() == tuple((rid, (rid - 1,)) for rid in range(1, 7)) + ((7, (99,)),)
    assert table.scan(limit=0) == ()
    assert table.scan(after_rid=0, limit=2) == ((1, (0,)), (2, (1,)))
    assert table.scan(after_rid=2, limit=2) == ((3, (2,)), (4, (3,)))
    assert table.scan(after_rid=4, limit=3) == ((5, (4,)), (6, (5,)), (7, (99,)))
    assert table.scan(after_rid=5, limit=1) == ((6, (5,)),)
    assert table.scan(after_rid=100) == ()
    assert table.scan(after_rid=1) == tuple(
        (rid, (99,)) if rid == 7 else (rid, (rid - 1,)) for rid in range(2, 8)
    )

    assert table.get_many([3, 99, 3, 1]) == ((2,), None, (2,), (0,))
    assert table.get_many([]) == ()
    assert table.get(99) is None
    for bad_rid in (0, -1, True, 1.0, 2**63, "1"):
        assert_error("INVALID_ARGUMENT", table.get, bad_rid)
        assert_error("INVALID_ARGUMENT", table.get_many, [1, bad_rid])
    assert table.count() == 7

    assert table.update(3, (333,)) is True
    assert table.get(3) == (333,)
    assert table.update(3, (3333,)) is True
    assert table.update(99, (1,)) is False
    assert table.delete(4) is True
    assert table.delete(4) is False
    new_rid = table.insert((888,))
    assert new_rid == 8
    assert table.get(3) == (3333,)

    # A failed batch must not insert any row from the batch.
    before = table.scan()
    assert_error("TYPE_ERROR", table.insert_many, [(1,), (2,), ("three",)])
    assert_error("TYPE_ERROR", table.insert_many, [(1,), (2, 3)])
    assert_error("TYPE_ERROR", table.insert, [1])
    assert table.scan() == before

    for bad_limit in (-1, True, 1.5, "2", 2**63):
        assert_error("INVALID_ARGUMENT", table.scan, limit=bad_limit)
        assert_error("INVALID_ARGUMENT", table.scan, after_rid=bad_limit)

    engine.commit()
    engine.begin()
    assert table.delete(1) is True
    rolled_back_rid = table.insert((1000,))
    assert rolled_back_rid == 9
    engine.rollback()
    assert table.get(9) is None
    assert table.get(8) == (888,)
    assert table.get(1) == (0,)

    # RIDs allocated inside a rolled-back transaction are not reused after a
    # reopen of the same table either.
    engine.close()
    again = Engine.open(db_dir)
    again.begin()
    reopened = again.open_table(1, ["INT"])
    assert reopened.insert((1001,)) == 10
    again.rollback()
    again.close()


def test_scalar_roundtrip_timestamp_rules_and_decimal_precision(db_dir):
    engine = Engine.open(db_dir)
    types = [
        "BOOL",
        "INT",
        "DECIMAL",
        "TEXT",
        "DATE",
        "TIMESTAMP",
        "TIMESTAMP_NTZ",
        "BYTES",
    ]
    engine.begin()
    table = engine.create_table(1, types)
    aware = datetime(2024, 1, 1, 8, 30, 15, 123456, tzinfo=timezone(timedelta(hours=8)))
    naive = datetime(2024, 1, 1, 8, 30, 15, 123456)
    decimals = [
        Decimal("0.00"),
        Decimal("-0.000"),
        Decimal("1.0"),
        Decimal("1E+5"),
        Decimal("1234567890123456789012345678901234567890.1234567890"),
        Decimal("-99999999999999999999999999999999999999.99999999999999999999"),
    ]
    rows = [
        (True, -5, decimals[0], "中文😀", date(2024, 2, 29), aware, naive, b"\x00\xff"),
        (False, 2**63 - 1, decimals[1], "", date(1, 1, 1), datetime(1, 1, 1, tzinfo=timezone.utc), datetime(1, 1, 1), b""),
        (None, None, None, None, None, None, None, None),
    ]
    rows.extend(
        (None, None, value, None, None, None, None, None) for value in decimals[2:]
    )
    rids = table.insert_many(rows)
    assert rids == tuple(range(1, len(rows) + 1))
    for rid, original in zip(rids, rows):
        returned = table.get(rid)
        assert returned == original
        for value, out in zip(original, returned):
            if isinstance(value, Decimal):
                assert out.as_tuple() == value.as_tuple()
    got = table.get(1)
    assert got[5].tzinfo is timezone.utc
    assert got[5].utcoffset() == timedelta(0)
    assert got[5] == aware
    assert got[6] == naive
    assert got[6].tzinfo is None
    assert got[4] == date(2024, 2, 29)
    assert got[7] == b"\x00\xff"
    engine.commit()
    engine.begin()

    # Rejected values leave the transaction and table untouched.
    before = table.scan()
    wrong_values = [
        ("BOOL", 1),
        ("BOOL", "true"),
        ("INT", True),
        ("INT", 2**63),
        ("INT", -(2**63) - 1),
        ("INT", 1.0),
        ("DECIMAL", 1.0),
        ("DECIMAL", Decimal("NaN")),
        ("DECIMAL", Decimal("Infinity")),
        ("DECIMAL", Decimal("-sNaN")),
        ("TEXT", b"text"),
        ("TEXT", "\ud800"),
        ("DATE", datetime(2024, 1, 1)),
        ("DATE", "2024-01-01"),
        ("TIMESTAMP", naive),
        ("TIMESTAMP_NTZ", aware),
        ("TIMESTAMP_NTZ", date(2024, 1, 1)),
        ("TIMESTAMP", datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1)))),
        (
            "TIMESTAMP",
            datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-1))),
        ),
        ("BYTES", "bytes"),
        ("BYTES", bytearray(b"x")),
    ]
    # Use a one-column table for precise per-value rejection checks.
    for type_code in types:
        small = engine.create_table(100 + types.index(type_code), [type_code])
        for bad_type, bad_value in wrong_values:
            if bad_type != type_code:
                continue
            assert_error("TYPE_ERROR", small.insert, (bad_value,))
        assert small.count() == 0
    assert table.scan() == before
    assert_error("TYPE_ERROR", table.insert, (1,) * 7)
    assert_error("TYPE_ERROR", table.insert, (True,) + (1,) * 6 + (b"x",))
    engine.rollback()
    engine.close()

    # Reopen verifies the exact scalar values survived serialization.
    again = Engine.open(db_dir)
    again.begin()
    reopened = again.open_table(1, types)
    assert reopened.scan() == tuple(zip(rids, rows))
    again.rollback()
    again.close()


def test_ddl_ids_schema_and_error_codes(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    assert engine.list_table_ids() == ()
    for bad_id in (0, -1, True, False, 1.0, "1", 2**63, -(2**63) - 1):
        assert_error("INVALID_ARGUMENT", engine.create_table, bad_id, ["INT"])
        assert_error("INVALID_ARGUMENT", engine.open_table, bad_id, ["INT"])
        assert_error("INVALID_ARGUMENT", engine.drop_table, bad_id)
    for bad_types in ([], ["INT", "NOPE"], ["int"], [1], "INT"):
        assert_error("INVALID_ARGUMENT", engine.create_table, 1, bad_types)
        assert_error("INVALID_ARGUMENT", engine.open_table, 1, bad_types)
    assert engine.list_table_ids() == ()

    first = engine.create_table(30, ["INT", "TEXT"])
    second = engine.create_table(4, ["BOOL"])
    third = engine.create_table(20, ["DECIMAL"])
    assert engine.list_table_ids() == (4, 20, 30)
    assert first.table_id == 30
    assert first.column_types == ("INT", "TEXT")
    assert second.column_types == ("BOOL",)
    assert third.column_types == ("DECIMAL",)
    assert_error("ALREADY_EXISTS", engine.create_table, 30, ["INT", "TEXT"])
    assert_error("NOT_FOUND", engine.open_table, 999, ["INT"])
    assert_error("NOT_FOUND", engine.drop_table, 999)
    assert_error("SCHEMA_MISMATCH", engine.open_table, 30, ["INT"])
    assert_error("SCHEMA_MISMATCH", engine.open_table, 30, ["TEXT", "INT"])
    assert_error("SCHEMA_MISMATCH", engine.open_table, 30, ["INT", "TEXT", "INT"])
    other_handle = engine.open_table(30, ["INT", "TEXT"])
    first.insert((1, "shared"))
    assert other_handle.count() == 1
    other_handle.insert((2, "shared"))
    assert first.scan() == ((1, (1, "shared")), (2, (2, "shared")))

    engine.drop_table(4)
    assert second.is_closed is True
    assert engine.list_table_ids() == (20, 30)
    assert_error("NOT_FOUND", engine.open_table, 4, ["BOOL"])
    assert_error("CLOSED", second.count)
    engine.rollback()
    assert engine.list_table_ids() == ()
    assert second.is_closed is True
    assert first.is_closed is True
    assert third.is_closed is True
    engine.close()


def test_commit_failure_terminal_closes_engine_and_releases_lock(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT"])
    table.insert((1,))
    engine.commit()

    backup, blocker = hide_wal(db_dir)
    engine.begin()
    table.insert((2,))
    error = assert_error("IO_ERROR", engine.commit)
    assert "commit failed" in error.message
    assert engine.is_closed is True
    assert engine.in_transaction is False
    assert table.is_closed is True
    assert_error("CLOSED", engine.begin)
    assert_error("CLOSED", engine.list_table_ids)
    assert_error("CLOSED", table.get, 1)
    engine.close()  # idempotent after terminal close
    assert engine.is_closed is True

    # The failed append did not destroy the previously committed WAL frame.
    restore_wal(backup, blocker)
    reopened = Engine.open(db_dir)
    assert reopened.list_table_ids() == (1,)
    reopened.begin()
    table = reopened.open_table(1, ["INT"])
    assert table.scan() == ((1, (1,)),)
    reopened.rollback()
    reopened.close()


def test_commit_with_no_mutations_and_uncommitted_close(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    engine.commit()
    assert engine.in_transaction is False
    engine.begin()
    table = engine.create_table(1, ["INT"])
    table.insert((5,))
    engine.commit()
    engine.begin()
    table.insert((6,))
    assert table.count() == 2
    engine.close()
    assert table.is_closed is True
    reopened = Engine.open(db_dir)
    reopened.begin()
    assert reopened.open_table(1, ["INT"]).scan() == ((1, (5,)),)
    reopened.rollback()
    reopened.close()


def test_rollback_and_close_write_failures_are_terminal(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT"])
    table.insert((1,))
    engine.commit()

    # Rollback writes the committed RID state again when a transaction has
    # advanced a table's RID high-water mark.  If that write fails, rollback
    # must terminal-close the engine and release the directory lock.
    backup, blocker = hide_wal(db_dir)
    engine.begin()
    table.insert((2,))
    error = assert_error("IO_ERROR", engine.rollback)
    assert "rollback failed" in error.message
    assert engine.is_closed is True
    assert engine.in_transaction is False
    assert table.is_closed is True
    assert_error("CLOSED", engine.rollback)
    engine.close()
    restore_wal(backup, blocker)

    second = Engine.open(db_dir)
    second.begin()
    second_table = second.open_table(1, ["INT"])
    assert second_table.scan() == ((1, (1,)),)
    backup, blocker = hide_wal(db_dir)
    second_table.insert((3,))
    error = assert_error("IO_ERROR", second.close)
    assert "rollback failed" in error.message
    assert second.is_closed is True
    assert second.in_transaction is False
    assert second_table.is_closed is True
    second.close()
    restore_wal(backup, blocker)

    third = Engine.open(db_dir)
    third.begin()
    assert third.open_table(1, ["INT"]).scan() == ((1, (1,)),)
    third.rollback()
    third.close()


def test_large_batch_and_many_lookups(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    table = engine.create_table(1, ["INT", "TEXT"])
    rows = [(i, f"value-{i}") for i in range(3000)]
    rids = table.insert_many(rows)
    assert len(rids) == 3000
    assert rids[0] == 1 and rids[-1] == 3000
    picked = [3000, 1, 1500, 1, 99]
    assert table.get_many(picked) == tuple(rows[i - 1] for i in picked)
    page = table.scan(after_rid=100, limit=50)
    assert len(page) == 50
    assert page[0] == (101, rows[100])
    assert page[-1] == (150, rows[149])
    assert table.count() == 3000
    engine.rollback()
    engine.close()
