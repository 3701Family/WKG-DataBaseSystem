"""Offline/cold backup and restore orchestration (framework v2.0).

The service must be stopped before calling these functions.  Opening the
source Engine acquires its directory lock; if a live service owns the data
directory the Engine rejects the open with DATA_DIR_IN_USE instead of copying
a hot, inconsistent directory.
"""

from __future__ import annotations

from pathlib import Path
import shutil

from db_service.storage.engine_gateway import EngineGateway


class BackupError(RuntimeError):
    pass


def _ensure_target_empty(target: str | Path) -> Path:
    destination = Path(target)
    if destination.exists():
        if not destination.is_dir() or any(destination.iterdir()):
            raise BackupError(f"backup target is not an empty directory: {destination}")
    else:
        destination.mkdir(parents=True)
    return destination


def _copy_data_dir(source: str | Path, target: str | Path) -> Path:
    src = Path(source)
    if not src.is_dir():
        raise BackupError(f"source data directory does not exist: {src}")
    destination = _ensure_target_empty(target)
    for entry in src.iterdir():
        if entry.is_dir():
            shutil.copytree(entry, destination / entry.name)
        else:
            shutil.copy2(entry, destination / entry.name)
    return destination


def cold_backup(source_data_dir: str | Path, target_dir: str | Path) -> Path:
    """Create a consistent cold backup of a stopped data directory.

    The source is opened and cleanly closed first (which completes recovery
    and releases the directory lock), then its complete data directory
    including WAL is copied.  The backup is reopened and validated before
    returning.
    """
    source = Path(source_data_dir)
    gateway = EngineGateway.open(str(source))
    try:
        if gateway.is_terminal_closed:
            raise BackupError("source Engine is not usable")
    finally:
        gateway.close()
    target = _copy_data_dir(source, target_dir)
    verify = EngineGateway.open(str(target))
    try:
        if verify.recovery_status not in ("clean", "recovered"):
            raise BackupError("backup verification failed")
    finally:
        verify.close()
    return target


def restore_backup(backup_dir: str | Path, target_data_dir: str | Path) -> Path:
    """Restore a cold backup into an empty target directory and validate it."""
    source = Path(backup_dir)
    if not source.is_dir():
        raise BackupError(f"backup directory does not exist: {source}")
    target = _copy_data_dir(source, target_data_dir)
    gateway = EngineGateway.open(str(target))
    try:
        if gateway.recovery_status not in ("clean", "recovered"):
            raise BackupError("restore verification failed")
    except BaseException:
        try:
            gateway.close(swallow=True)
        except Exception:
            pass
        raise
    finally:
        try:
            gateway.close()
        except Exception:
            pass
    return target
