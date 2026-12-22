from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import cmp_to_key
import random

import pytest

import db_hotpath
from db_hotpath import HotpathError, SortField, sort_indices


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code


def test_module_metadata_and_sort_field_properties():
    assert db_hotpath.API_VERSION == 2
    assert isinstance(db_hotpath.ENGINE_VERSION, str)
    assert isinstance(db_hotpath.CAPABILITIES, tuple)
    assert "crash_recovery" in db_hotpath.CAPABILITIES

    default = SortField()
    assert default.descending is False
    assert default.nulls_first is None
    field = SortField(descending=True, nulls_first=False)
    assert field.descending is True
    assert field.nulls_first is False
    with pytest.raises(AttributeError):
        field.descending = False


def test_multi_key_directions_and_null_placement():
    keys = [
        (2, "b"),
        (1, "c"),
        (2, "a"),
        (None, "z"),
        (1, None),
        (2, None),
    ]
    fields = [SortField(), SortField(descending=True)]
    assert sort_indices(keys, fields) == (4, 1, 5, 0, 2, 3)
    assert sort_indices(keys, fields, limit=3) == (4, 1, 5)
    assert sort_indices(keys, fields, limit=0) == ()
    assert sort_indices(keys, fields, limit=100) == (4, 1, 5, 0, 2, 3)

    desc_nulls_last = [SortField(True), SortField(True, False)]
    assert sort_indices(keys, desc_nulls_last) == (3, 0, 2, 5, 1, 4)
    explicit = [SortField(False, True), SortField(True, True)]
    assert sort_indices(keys, explicit) == (3, 4, 1, 5, 0, 2)


def test_stability_and_top_n_keep_earliest_equal_rows():
    keys = [(1,), (0,), (1,), (1,), (0,), (1,)]
    fields = [SortField()]
    expected = (1, 4, 0, 2, 3, 5)
    assert sort_indices(keys, fields) == expected
    for limit in range(len(keys) + 2):
        assert sort_indices(keys, fields, limit=limit) == expected[:limit]


@pytest.mark.parametrize(
    "values, expected, descending_expected",
    [
        ([False, True, False], [0, 2, 1], [1, 0, 2]),
        ([3, -5, 0, 2], [1, 2, 3, 0], [0, 3, 2, 1]),
        ([Decimal("1.00"), Decimal("0.9"), Decimal("1E+0"), Decimal("-0")],
         [3, 1, 0, 2], [0, 2, 1, 3]),
        (["é", "z", "a", "中"], [2, 1, 0, 3], [3, 0, 1, 2]),
        ([date(2024, 1, 2), date(2023, 12, 31), date(2024, 1, 1)],
         [1, 2, 0], [0, 2, 1]),
        ([b"\xff", b"\x00\x01", b"\x00", b""], [3, 2, 1, 0], [0, 1, 2, 3]),
    ],
)
def test_scalar_type_orderings(values, expected, descending_expected):
    keys = [(value,) for value in values]
    assert sort_indices(keys, [SortField()]) == tuple(expected)
    assert sort_indices(keys, [SortField(True)]) == tuple(descending_expected)


def test_decimal_orders_by_exact_value_not_representation():
    values = [
        Decimal("-1E+10"),
        Decimal("1.0"),
        Decimal("1.0000000000000000000000000000000000000001"),
        Decimal("-0.000"),
        Decimal("0E+100"),
        Decimal("0.9999999999999999999999999999999999999999"),
    ]
    result = sort_indices([(value,) for value in values], [SortField()])
    assert result == (0, 3, 4, 5, 1, 2)
    assert sort_indices(
        [(Decimal("1.0"),), (Decimal("1.000"),), (Decimal("1E+0"),),],
        [SortField()],
    ) == (0, 1, 2)


def test_timestamp_absolute_order_and_naive_wall_clock_order():
    utc = timezone.utc
    plus8 = timezone(timedelta(hours=8))
    aware = [
        datetime(2024, 1, 1, 8, 0, tzinfo=plus8),
        datetime(2023, 12, 31, 23, 59, 59, 999999, tzinfo=utc),
        datetime(2024, 1, 1, 0, 0, 0, 1, tzinfo=utc),
        None,
    ]
    keys = [(value,) for value in aware]
    assert sort_indices(keys, [SortField()]) == (1, 0, 2, 3)
    naive = [
        datetime(2024, 1, 1, 23, 59, 59, 999999),
        datetime(2024, 1, 1, 0, 0),
        None,
    ]
    assert sort_indices([(value,) for value in naive], [SortField()]) == (1, 0, 2)


def test_empty_input_and_ignored_fields_length():
    assert sort_indices([], []) == ()
    assert sort_indices((), [SortField()] * 20, limit=0) == ()
    assert sort_indices([], [SortField()], limit=10) == ()


def test_validation_errors_are_hotpath_errors():
    field = [SortField()]
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,), (2, 3)], field)
    assert_error("INVALID_ARGUMENT", sort_indices, [()], [])
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,), (2,)], [])
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,)], [SortField(), SortField()])
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,)], field, limit=-1)
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,)], field, limit=True)
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,)], field, limit=1.5)
    assert_error("INVALID_ARGUMENT", sort_indices, [(1,)], [object()])
    assert_error("TYPE_ERROR", sort_indices, [(1,), (True,)], field)
    assert_error("TYPE_ERROR", sort_indices, [(1,), (Decimal("1"),)], field)
    assert_error("TYPE_ERROR", sort_indices, [(date(2024, 1, 1),),
                                              (datetime(2024, 1, 1),)], field)
    aware = datetime(2024, 1, 1, tzinfo=timezone.utc)
    naive = datetime(2024, 1, 1)
    assert_error("TYPE_ERROR", sort_indices, [(aware,), (naive,)], field)
    assert_error("TYPE_ERROR", sort_indices, [(Decimal("NaN"),)], field)
    assert_error("TYPE_ERROR", sort_indices, [(Decimal("Infinity"),)], field)
    assert_error("TYPE_ERROR", sort_indices, [(2**63,)], field)
    assert_error("TYPE_ERROR", sort_indices, [([1],)], field)
    assert_error("TYPE_ERROR", sort_indices, [(object(),)], field)


def test_binding_mistakes_remain_type_errors():
    with pytest.raises(TypeError):
        sort_indices(123, [])
    with pytest.raises(TypeError):
        sort_indices([], [SortField()], 1)
    with pytest.raises(TypeError):
        sort_indices([(1,)], [SortField()], limit=1, unknown=True)
    with pytest.raises(TypeError):
        sort_indices([(1,)], [SortField()], 1)


def test_randomized_reference_order_full_and_top_n():
    rng = random.Random(20261222)
    keys = [
        (
            None if rng.random() < 0.2 else rng.randrange(-5, 6),
            None if rng.random() < 0.2 else rng.choice("abcde"),
        )
        for _ in range(250)
    ]
    fields = [
        SortField(descending=rng.choice([False, True]), nulls_first=rng.choice([None, False, True])),
        SortField(descending=rng.choice([False, True]), nulls_first=rng.choice([None, False, True])),
    ]

    def compare(left_index, right_index):
        left = keys[left_index]
        right = keys[right_index]
        for column, field in enumerate(fields):
            a, b = left[column], right[column]
            nulls_first = field.descending if field.nulls_first is None else field.nulls_first
            if a is None or b is None:
                if a is None and b is None:
                    continue
                result = -1 if (a is None) == nulls_first else 1
                return result
            result = (a > b) - (a < b)
            if field.descending:
                result = -result
            if result:
                return result
        return left_index - right_index

    expected = tuple(sorted(range(len(keys)), key=cmp_to_key(compare)))
    assert sort_indices(keys, fields) == expected
    for limit in (0, 1, 2, 7, 50, 249, 250, 251):
        assert sort_indices(keys, fields, limit=limit) == expected[:limit]


def test_sort_indices_can_run_concurrently_from_python_threads():
    from concurrent.futures import ThreadPoolExecutor

    def worker(seed):
        rng = random.Random(seed)
        keys = [
            (rng.randrange(-20, 21), rng.choice("abcdefgh"), rng.randrange(10))
            for _ in range(2500)
        ]
        fields = [SortField(), SortField(descending=True), SortField(False, True)]
        expected = tuple(
            sorted(
                range(len(keys)),
                key=lambda i: (
                    keys[i][0],
                    -ord(keys[i][1]),
                    keys[i][2],
                    i,
                ),
            )
        )
        for limit in (None, 0, 1, 17, 1000):
            actual = sort_indices(keys, fields, limit=limit)
            assert actual == (expected if limit is None else expected[:limit])
        return len(keys)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(worker, (1, 2, 3, 4))) == [2500] * 4
