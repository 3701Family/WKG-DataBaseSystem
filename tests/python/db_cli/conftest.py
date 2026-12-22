from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PYTHON_SRC = ROOT / "src" / "python"
if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

build_dir = os.environ.get("DB_HOTPATH_BUILD_DIR")
if build_dir and build_dir not in sys.path:
    sys.path.insert(0, build_dir)


@pytest.fixture
def db_dir():
    root = Path(os.environ.get("DB_HOTPATH_TEST_ROOT") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"db_cli_{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def live_service(db_dir):
    from db_service.config import Config
    from db_service.service import DatabaseService

    service = DatabaseService(
        Config(
            host="127.0.0.1",
            port=0,
            data_dir=os.path.join(db_dir, "data"),
            bootstrap_admin_username="admin",
            bootstrap_admin_password="admin",
            enable_v1_legacy=True,
        )
    )
    service.start()
    service.start_http()
    try:
        yield service, "127.0.0.1", service.http_server.port
    finally:
        service.stop()
