import os
from pathlib import Path
import subprocess
import sys

import pytest

import db_hotpath
from db_hotpath import Engine, HotpathError


def assert_error(code, callable_, *args, **kwargs):
    with pytest.raises(HotpathError) as caught:
        callable_(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def test_public_api_matches_the_typed_contract():
    assert db_hotpath.API_VERSION == 2
    assert isinstance(db_hotpath.ENGINE_VERSION, str)
    assert db_hotpath.ENGINE_VERSION
    assert isinstance(db_hotpath.CAPABILITIES, tuple)
    assert all(isinstance(name, str) for name in db_hotpath.CAPABILITIES)
    assert "crash_recovery" in db_hotpath.CAPABILITIES
    assert "storage_encryption" in db_hotpath.CAPABILITIES
    assert issubclass(db_hotpath.HotpathError, Exception)

    module_members = {
        "API_VERSION",
        "ENGINE_VERSION",
        "CAPABILITIES",
        "HotpathError",
        "SortField",
        "Engine",
        "TableStore",
        "BPlusTreeIndex",
        "sort_indices",
    }
    assert module_members <= set(dir(db_hotpath))
    assert callable(db_hotpath.sort_indices)

    expected_callables = {
        "Engine": {
            "open",
            "close",
            "begin",
            "commit",
            "rollback",
            "create_table",
            "open_table",
            "drop_table",
            "create_index",
            "open_index",
            "drop_index",
            "list_table_ids",
            "list_index_ids",
        },
        "TableStore": {
            "insert",
            "insert_many",
            "get",
            "get_many",
            "update",
            "delete",
            "scan",
            "count",
            "close",
        },
        "BPlusTreeIndex": {
            "insert",
            "insert_many",
            "delete",
            "lookup",
            "prefix_lookup",
            "prefix_range",
            "range",
            "close",
        },
    }
    expected_properties = {
        "SortField": {"descending", "nulls_first"},
        "Engine": {"is_closed", "in_transaction", "recovery_status", "is_encrypted"},
        "TableStore": {"table_id", "column_types", "is_closed"},
        "BPlusTreeIndex": {"index_id", "key_types", "unique", "is_closed"},
    }
    for class_name, names in expected_callables.items():
        class_object = getattr(db_hotpath, class_name)
        for name in names:
            assert callable(getattr(class_object, name)), (class_name, name)
    for class_name, names in expected_properties.items():
        class_object = getattr(db_hotpath, class_name)
        for name in names:
            descriptor = getattr(class_object, name)
            assert not callable(descriptor), (class_name, name)

    # HotpathError instances expose the documented stable code and message.
    error = assert_error("INVALID_ARGUMENT", Engine.open, "")
    assert error.code == "INVALID_ARGUMENT"
    assert isinstance(error.message, str)
    assert error.message
    assert error.args == (error.code, error.message)


CHILD_OPEN_SCRIPT = """
from db_hotpath import Engine, HotpathError
import sys

try:
    engine = Engine.open(sys.argv[1])
except HotpathError as error:
    print(error.code)
    sys.exit(0 if error.code == "DATA_DIR_IN_USE" else 2)
else:
    engine.close()
    print("OPENED")
    sys.exit(3 if sys.argv[2] == "expect_in_use" else 0)
"""


def _child_environment():
    environment = os.environ.copy()
    module_directory = str(Path(db_hotpath.__file__).resolve().parent)
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        module_directory
        if not existing
        else module_directory + os.pathsep + existing
    )
    return environment


def test_directory_lock_is_exclusive_across_python_processes(db_dir):
    engine = Engine.open(db_dir)
    try:
        blocked = subprocess.run(
            [
                sys.executable,
                "-c",
                CHILD_OPEN_SCRIPT,
                db_dir,
                "expect_in_use",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=_child_environment(),
        )
        assert blocked.returncode == 0, (blocked.stdout, blocked.stderr)
        assert blocked.stdout.strip() == "DATA_DIR_IN_USE"
    finally:
        engine.close()

    available = subprocess.run(
        [sys.executable, "-c", CHILD_OPEN_SCRIPT, db_dir, "expect_open"],
        capture_output=True,
        text=True,
        timeout=30,
        env=_child_environment(),
    )
    assert available.returncode == 0, (available.stdout, available.stderr)
    assert available.stdout.strip() == "OPENED"
