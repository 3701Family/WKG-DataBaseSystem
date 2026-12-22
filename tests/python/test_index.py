from functools import cmp_to_key
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import random

import pytest

from db_hotpath import Engine, HotpathError


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def compare_value(left, right):
    if left is None or right is None:
        if left is None and right is None:
            return 0
        return 1 if left is None else -1
    if isinstance(left, Decimal):
        left, right = left.normalize(), right.normalize()
    return (left > right) - (left < right)


def compare_key(left, right):
    for a, b in zip(left, right):
        order = compare_value(a, b)
        if order:
            return order
    return 0


def compare_entry(left, right):
    order = compare_key(left[0], right[0])
    return order if order else (left[1] > right[1]) - (left[1] < right[1])


def test_index_ddl_ids_schema_and_handle_lifecycle(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    assert engine.list_index_ids() == ()
    for bad_id in (0, -1, True, False, 1.0, "1", 2**63, -(2**63) - 1):
        assert_error("INVALID_ARGUMENT", engine.create_index, bad_id, ["INT"])
        assert_error("INVALID_ARGUMENT", engine.open_index, bad_id, ["INT"])
        assert_error("INVALID_ARGUMENT", engine.drop_index, bad_id)
    for bad_types in ([], ["NOPE"], ["int"], [1], "INT"):
        assert_error("INVALID_ARGUMENT", engine.create_index, 1, bad_types)
        assert_error("INVALID_ARGUMENT", engine.open_index, 1, bad_types)
    assert engine.list_index_ids() == ()
    assert_error("NOT_FOUND", engine.open_index, 20, ["INT"])
    assert_error("NOT_FOUND", engine.drop_index, 20)

    # Table and index ID namespaces are independent and each list is sorted.
    table = engine.create_table(7, ["INT"])
    index = engine.create_index(7, ["INT", "TEXT"])
    small = engine.create_index(2, ["BOOL"])
    assert engine.list_table_ids() == (7,)
    assert engine.list_index_ids() == (2, 7)
    assert index.index_id == 7
    assert index.key_types == ("INT", "TEXT")
    assert index.unique is False
    assert small.unique is False
    assert_error("ALREADY_EXISTS", engine.create_index, 7, ["INT", "TEXT"])
    assert_error("ALREADY_EXISTS", engine.create_index, 7, ["TEXT"])
    assert_error("SCHEMA_MISMATCH", engine.open_index, 7, ["INT"])
    assert_error("SCHEMA_MISMATCH", engine.open_index, 7, ["INT", "TEXT", "INT"])
    assert_error("SCHEMA_MISMATCH", engine.open_index, 7, ["INT", "TEXT"], unique=True)
    other = engine.open_index(7, ["INT", "TEXT"])
    index.insert((1, "a"), 10)
    assert other.lookup((1, "a")) == (10,)
    assert table.table_id == 7

    # Closing one handle does not affect another handle or the data.
    other.close()
    assert other.is_closed is True
    assert index.is_closed is False
    assert_error("CLOSED", other.lookup, (1, "a"))
    assert_error("CLOSED", other.insert, (1, "b"), 11)
    assert index.lookup((1, "a")) == (10,)
    other.close()

    engine.drop_index(2)
    assert small.is_closed is True
    assert engine.list_index_ids() == (7,)
    assert_error("NOT_FOUND", engine.open_index, 2, ["BOOL"])
    assert_error("CLOSED", small.lookup, (True,))
    assert engine.list_table_ids() == (7,)
    assert_error("NOT_FOUND", engine.drop_index, 999)

    engine.rollback()
    assert engine.list_index_ids() == ()
    assert index.is_closed is True
    assert table.is_closed is True
    engine.close()
    assert_error("CLOSED", index.lookup, (1, "a"))

    reopened = Engine.open(db_dir)
    assert reopened.list_index_ids() == ()
    reopened.begin()
    assert reopened.list_table_ids() == ()
    reopened.rollback()
    reopened.close()


def test_index_writes_require_transaction_and_binding_errors(db_dir):
    engine = Engine.open(db_dir)
    assert_error("NO_ACTIVE_TRANSACTION", engine.create_index, 1, ["INT"])
    assert_error("NO_ACTIVE_TRANSACTION", engine.drop_index, 1)
    engine.begin()
    index = engine.create_index(1, ["INT"])
    rid = 1
    engine.rollback()
    # A handle from a rolled-back creation is closed and writes fail as CLOSED.
    assert_error("CLOSED", index.insert, (1,), rid)

    engine.begin()
    index = engine.create_index(1, ["INT"])
    engine.commit()
    assert_error("NO_ACTIVE_TRANSACTION", index.insert, (1,), rid)
    assert_error("NO_ACTIVE_TRANSACTION", index.insert_many, [((1,), rid)])
    assert_error("NO_ACTIVE_TRANSACTION", index.delete, (1,), rid)
    assert index.lookup((1,)) == ()

    engine.begin()
    for bad_rid in (0, -1, True, 1.0, "1", 2**63):
        assert_error("INVALID_ARGUMENT", index.insert, (1,), bad_rid)
        assert_error("INVALID_ARGUMENT", index.delete, (1,), bad_rid)
    for bad_key in ((), (1, 2), (True,), ("1",), [1]):
        assert_error("TYPE_ERROR", index.insert, bad_key, 1)
        assert_error("TYPE_ERROR", index.lookup, bad_key)
    assert_error("TYPE_ERROR", index.insert_many, [((1,), 1), [1]])
    assert_error("INVALID_ARGUMENT", index.insert_many, [((1,), 1), ((1,), "2")])
    assert_error("INVALID_ARGUMENT", index.insert_many, [((1,), 1), ((1,), True)])
    assert index.lookup((1,)) == ()

    with pytest.raises(TypeError):
        index.insert_many(123)
    with pytest.raises(TypeError):
        index.lookup((1,), 5)
    with pytest.raises(TypeError):
        index.range(None, None, True)
    with pytest.raises(TypeError):
        engine.create_index(2, ["INT"], True)

    assert_error("INVALID_ARGUMENT", index.prefix_lookup, ())
    assert_error("INVALID_ARGUMENT", index.prefix_lookup, (1, 2))
    assert_error("TYPE_ERROR", index.prefix_lookup, (True,))
    assert_error("INVALID_ARGUMENT", index.prefix_range, 0)
    assert_error("INVALID_ARGUMENT", index.prefix_range, 2)
    assert_error("INVALID_ARGUMENT", index.prefix_range, True)
    assert_error("TYPE_ERROR", index.prefix_range, 1, (True,))
    assert_error("TYPE_ERROR", index.prefix_range, 1, (1, 2))
    assert_error("TYPE_ERROR", index.range, (1, 2))
    assert_error("TYPE_ERROR", index.range, (True,))
    assert_error("INVALID_ARGUMENT", index.lookup, (1,), limit=-1)
    assert_error("INVALID_ARGUMENT", index.lookup, (1,), limit=True)
    assert_error("INVALID_ARGUMENT", index.prefix_lookup, (1,), limit=-1)
    assert_error("INVALID_ARGUMENT", index.prefix_range, 1, limit=-1)
    assert_error("INVALID_ARGUMENT", index.range, limit=-1)
    engine.rollback()
    engine.close()


def test_nonunique_lookup_prefix_and_range_order(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    index = engine.create_index(1, ["INT", "TEXT"])
    entries = [
        ((1, "a"), 1),
        ((1, "a"), 2),
        ((1, "a"), 4),
        ((1, None), 3),
        ((2, "a"), 5),
        ((2, "b"), 6),
        ((None, "z"), 7),
        ((None, None), 8),
    ]
    index.insert_many(entries)
    full_order = (1, 2, 4, 3, 5, 6, 7, 8)
    assert index.lookup((1, "a")) == (1, 2, 4)
    assert index.lookup((1, None)) == (3,)
    assert index.lookup((None, "z")) == (7,)
    assert index.lookup((None, None)) == (8,)
    assert index.lookup((99, "missing")) == ()
    assert index.prefix_lookup((1,)) == (1, 2, 4, 3)
    assert index.prefix_lookup((None,)) == (7, 8)
    assert index.prefix_lookup((1,), limit=0) == ()
    assert index.prefix_lookup((1,), limit=2) == (1, 2)
    assert index.range() == full_order
    assert index.lookup((1, "a"), limit=0) == ()
    assert index.lookup((1, "a"), limit=2) == (1, 2)
    assert index.lookup((1, "a"), limit=99) == (1, 2, 4)

    # Idempotent exact entries do not create duplicates; non-unique keys do
    # allow multiple RIDs.
    index.insert((1, "a"), 1)
    index.insert((1, "a"), 3)
    index.insert_many([((1, "a"), 2), ((1, "a"), 2), ((2, "a"), 5)])
    assert index.lookup((1, "a")) == (1, 2, 3, 4)
    assert index.delete((1, "a"), 3) is True
    assert index.delete((1, "a"), 3) is False
    assert index.lookup((1, "a")) == (1, 2, 4)

    assert index.range((1, None), (2, "b")) == (3, 5)
    assert index.range((1, None), (2, "b"), high_inclusive=True) == (3, 5, 6)
    assert index.range((1, None), (2, "b"), low_inclusive=False) == (5,)
    assert index.range((1, "a"), (1, "a"),
                       low_inclusive=True, high_inclusive=True) == (1, 2, 4)
    assert index.range((1, "a"), (1, "a")) == ()
    assert index.range(low=(2, "b"), high=(1, None)) == ()
    assert index.range(low=(None, None)) == (8,)
    assert index.range(high=(None, None)) == (1, 2, 4, 3, 5, 6, 7)
    assert index.range(high=(None, None), high_inclusive=True) == full_order
    assert index.range(limit=0) == ()
    assert index.range(limit=3) == (1, 2, 4)
    assert index.range(limit=100) == full_order
    assert index.range(low=(1, "a"), high=(None, None), limit=3) == (1, 2, 4)

    assert index.prefix_range(1, (1,), (2,),
                              low_inclusive=True, high_inclusive=True) == (1, 2, 4, 3, 5, 6)
    assert index.prefix_range(1, (1,), (2,), high_inclusive=False) == (1, 2, 4, 3)
    assert index.prefix_range(1, (1,), (2,), low_inclusive=False,
                              high_inclusive=True) == (5, 6)
    assert index.prefix_range(1, (2,), (2,), low_inclusive=True,
                              high_inclusive=True) == (5, 6)
    assert index.prefix_range(1, (2,), (1,)) == ()
    assert index.prefix_range(1, None, (1,), high_inclusive=True) == (1, 2, 4, 3)
    assert index.prefix_range(1, None, (None,)) == (1, 2, 4, 3, 5, 6)
    assert index.prefix_range(1, (None,), None) == (7, 8)
    assert index.prefix_range(2, (1, None), (1, None),
                              low_inclusive=True, high_inclusive=True) == (3,)
    assert index.prefix_range(1, None, None, limit=0) == ()
    assert index.prefix_range(1, None, None, limit=3) == (1, 2, 4)
    assert index.prefix_range(1, None, None, limit=100) == full_order
    engine.commit()
    engine.close()


def test_unique_exact_numeric_and_null_semantics(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    index = engine.create_index(1, ["DECIMAL", "INT"], unique=True)
    assert index.unique is True
    index.insert((Decimal("1.0"), 1), 10)
    index.insert((Decimal("1.000"), 1), 10)  # same value and RID: idempotent
    assert_error("UNIQUE_VIOLATION", index.insert, (Decimal("1E+0"), 1), 11)
    assert_error("UNIQUE_VIOLATION", index.insert, (Decimal("1"), 1), 12)
    assert index.lookup((Decimal("1.000"), 1)) == (10,)
    index.insert((Decimal("1.0"), 2), 11)
    index.insert((Decimal("1.0"), 2), 11)
    index.insert((Decimal("1.0"), None), 12)
    index.insert((Decimal("1.000"), None), 13)
    index.insert((None, 1), 14)
    index.insert((None, 1), 15)
    assert index.lookup((Decimal("1.0"), None)) == (12, 13)
    assert index.lookup((None, 1)) == (14, 15)
    assert index.range((Decimal("1.0"), 2), (Decimal("1.0"), 2),
                       high_inclusive=True) == (11,)
    assert index.delete((Decimal("1.000"), 1), 10) is True
    assert index.delete((Decimal("1"), 1), 10) is False
    index.insert((Decimal("1.00"), 1), 16)
    assert index.lookup((Decimal("1"), 1)) == (16,)

    # Batch-level uniqueness: conflicts against existing data or earlier in the
    # same batch reject the whole call and leave the index untouched.
    before = index.range()
    assert_error("UNIQUE_VIOLATION", index.insert_many,
                 [((Decimal("2"), 1), 20), ((Decimal("2.00"), 1), 21)])
    assert index.range() == before
    assert_error("UNIQUE_VIOLATION", index.insert_many,
                 [((Decimal("3"), 1), 22), ((Decimal("1"), 1), 23)])
    assert index.range() == before
    assert index.lookup((Decimal("2"), 1)) == ()
    assert index.lookup((Decimal("3"), 1)) == ()
    index.insert_many([
        ((Decimal("3"), 1), 22),
        ((Decimal("3.0"), 1), 22),
        ((Decimal("3"), None), 24),
        ((None, None), 25),
        ((None, None), 26),
    ])
    assert index.lookup((Decimal("3"), 1)) == (22,)
    assert index.lookup((Decimal("3"), None)) == (24,)
    assert index.lookup((None, None)) == (25, 26)
    engine.commit()
    engine.close()

    reopened = Engine.open(db_dir)
    reopened.begin()
    index = reopened.open_index(1, ["DECIMAL", "INT"], unique=True)
    assert index.lookup((Decimal("3.000"), 1)) == (22,)
    assert_error("UNIQUE_VIOLATION", index.insert, (Decimal("3E+0"), 1), 99)
    assert_error("SCHEMA_MISMATCH", reopened.open_index, 1, ["DECIMAL", "INT"])
    reopened.rollback()
    reopened.close()


def test_index_rollback_restore_drop_and_table_atomicity(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    index = engine.create_index(10, ["INT"])
    index.insert_many([((1,), 101), ((2,), 102), ((2,), 103)])
    engine.commit()
    assert engine.list_index_ids() == (10,)

    engine.begin()
    index.insert((3,), 104)
    assert index.delete((1,), 101) is True
    assert index.delete((2,), 103) is True
    engine.rollback()
    assert index.range() == (101, 102, 103)

    # Dropping the index invalidates the old handle immediately; rollback
    # restores data behind a new handle, never by reviving the old one.
    engine.begin()
    engine.drop_index(10)
    assert index.is_closed is True
    assert engine.list_index_ids() == ()
    engine.rollback()
    assert index.is_closed is True
    assert engine.list_index_ids() == (10,)
    assert_error("CLOSED", index.range)
    restored = engine.open_index(10, ["INT"])
    assert restored.range() == (101, 102, 103)
    assert restored is not index

    engine.begin()
    temporary = engine.create_index(11, ["TEXT"])
    temporary.insert(("x",), 1)
    assert engine.list_index_ids() == (10, 11)
    engine.rollback()
    assert temporary.is_closed is True
    assert engine.list_index_ids() == (10,)

    # Table rows and index entries are rolled back together.
    engine.begin()
    table = engine.create_table(77, ["INT"])
    same_id_index = engine.create_index(77, ["INT"], unique=True)
    rid = table.insert((5,))
    same_id_index.insert((5,), rid)
    assert engine.list_table_ids() == (77,)
    assert engine.list_index_ids() == (10, 77)
    engine.rollback()
    assert engine.list_table_ids() == ()
    assert engine.list_index_ids() == (10,)
    assert table.is_closed is True
    assert same_id_index.is_closed is True

    engine.begin()
    restored.insert((4,), 105)
    engine.commit()
    restored.close()
    engine.close()

    again = Engine.open(db_dir)
    again.begin()
    reopened = again.open_index(10, ["INT"])
    assert reopened.range() == (101, 102, 103, 105)
    again.rollback()
    again.close()


def test_index_timestamp_and_bytes_ordering(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    aware = engine.create_index(1, ["TIMESTAMP"])
    plus8 = timezone(timedelta(hours=8))
    utc = timezone.utc
    entries = [
        ((datetime(2024, 1, 1, 8, 0, tzinfo=plus8),), 1),
        ((datetime(2024, 1, 1, 0, 0, tzinfo=utc),), 2),  # same instant as 1
        ((datetime(2023, 12, 31, 23, 59, 59, 999999, tzinfo=utc),), 3),
        ((None,), 4),
    ]
    aware.insert_many(entries)
    assert aware.lookup((datetime(2024, 1, 1, 8, 0, tzinfo=plus8),)) == (1, 2)
    assert aware.range() == (3, 1, 2, 4)
    naive = engine.create_index(2, ["TIMESTAMP_NTZ"])
    naive.insert_many([
        ((datetime(2024, 1, 1, 0, 0),), 10),
        ((datetime(2024, 1, 1, 8, 0),), 11),
        ((datetime(2023, 12, 31, 23, 59),), 12),
    ])
    assert naive.range() == (12, 10, 11)
    assert_error("TYPE_ERROR", naive.insert, (datetime(2024, 1, 1, tzinfo=utc),), 13)
    assert_error("TYPE_ERROR", aware.insert, (datetime(2024, 1, 1),), 13)
    binary = engine.create_index(3, ["BYTES"])
    binary.insert_many([((b"\xff",), 1), ((b"\x00\x01",), 2), ((b"\x00",), 3), ((b"",), 4)])
    assert binary.range() == (4, 3, 2, 1)
    engine.commit()
    engine.close()


def test_deep_tree_split_merge_and_range_after_deletions(db_dir):
    """Regression: multi-level trees must survive the height-reducing merge."""
    engine = Engine.open(db_dir)
    engine.begin()
    index = engine.create_index(1, ["INT", "TEXT"])
    count = 3500
    entries = [
        ((None if i % 151 == 0 else i, None if i % 37 == 0 else f"{i:05d}"), i + 1)
        for i in range(count)
    ]
    index.insert_many(entries)
    model = sorted(entries, key=cmp_to_key(compare_entry))
    assert index.range() == tuple(rid for _, rid in model)
    assert index.range(limit=37) == tuple(rid for _, rid in model[:37])

    rng = random.Random(42)
    shuffled = list(entries)
    rng.shuffle(shuffled)
    alive = {rid: True for _, rid in entries}
    for step, (key, rid) in enumerate(shuffled[:3000]):
        assert index.delete(key, rid) is True
        assert index.delete(key, rid) is False
        alive[rid] = False
        if step % 200 == 199 or step == 2999:
            expected = tuple(r for _, r in model if alive[r])
            assert index.range() == expected
            assert index.range(limit=11) == expected[:11]
            if expected:
                assert index.lookup(key, limit=3) == ()
    # Exactly the 500 undeleted entries remain.
    remaining = tuple(rid for _, rid in model if alive[rid])
    assert len(remaining) == 500
    assert index.range() == remaining
    engine.commit()
    engine.close()

    reopened = Engine.open(db_dir)
    reopened.begin()
    index = reopened.open_index(1, ["INT", "TEXT"])
    assert index.range() == remaining
    reopened.rollback()
    reopened.close()


def test_index_snapshot_corruption_reports_internal_error(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    index = engine.create_index(1, ["INT"])
    index.insert((1,), 10)
    engine.commit()
    engine.close()

    from pathlib import Path
    snapshot = Path(db_dir) / "hotpath.snapshot"
    raw = bytearray(snapshot.read_bytes())
    raw[-1] ^= 0xFF
    snapshot.write_bytes(raw)
    with pytest.raises(HotpathError) as caught:
        Engine.open(db_dir)
    assert caught.value.code == "INTERNAL_ERROR"
    # The failed open must have released the exclusive directory lock.
    with pytest.raises(HotpathError) as caught:
        Engine.open(db_dir)
    assert caught.value.code == "INTERNAL_ERROR"


def test_index_can_be_drained_and_reused(db_dir):
    engine = Engine.open(db_dir)
    engine.begin()
    index = engine.create_index(1, ["INT"])
    engine.commit()
    entries = [((i,), i + 1) for i in range(1200)]
    engine.begin()
    index.insert_many(entries)
    order = list(entries)
    random.Random(9).shuffle(order)
    for key, rid in order:
        assert index.delete(key, rid) is True
    assert index.range() == ()
    assert index.lookup((42,)) == ()
    assert index.prefix_lookup((42,)) == ()
    engine.commit()

    engine.begin()
    index.insert((42,), 777)
    assert index.range() == (777,)
    engine.rollback()
    assert index.range() == ()
    engine.begin()
    index.insert_many([((3,), 1), ((1,), 2), ((2,), 3)])
    engine.commit()
    index.close()
    engine.close()

    again = Engine.open(db_dir)
    again.begin()
    reopened = again.open_index(1, ["INT"])
    assert reopened.range() == (2, 3, 1)
    again.rollback()
    reopened.close()
    again.close()
