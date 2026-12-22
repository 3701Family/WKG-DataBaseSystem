import os
from pathlib import Path
import shutil
import tempfile
import uuid

import pytest


@pytest.fixture
def db_dir():
    """Create an ordinary directory, without relying on pytest's tmp_path ACLs."""
    root = Path(os.environ.get("DB_HOTPATH_TEST_ROOT") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"db_hotpath_{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)
