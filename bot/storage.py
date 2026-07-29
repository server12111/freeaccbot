import os
import sqlite3
from pathlib import Path
from typing import BinaryIO, Optional


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEGACY_DATABASE_PATH = PROJECT_ROOT / "data" / "bot.db"

_instance_lock_file: Optional[BinaryIO] = None


def prepare_storage(database_path: str, sessions_path: str, backups_path: str) -> bool:
    """Create storage directories and migrate the legacy database if needed."""
    target = Path(database_path).resolve()
    Path(sessions_path).resolve().mkdir(parents=True, exist_ok=True)
    Path(backups_path).resolve().mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)

    legacy = LEGACY_DATABASE_PATH.resolve()
    if (
        target == legacy
        or (target.exists() and target.stat().st_size > 0)
        or not legacy.exists()
    ):
        return False

    source = sqlite3.connect(str(legacy))
    destination = sqlite3.connect(str(target))
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return True


def acquire_instance_lock(database_path: str) -> bool:
    """Prevent two bot processes from polling and writing one database."""
    global _instance_lock_file
    if _instance_lock_file is not None:
        return True

    lock_path = Path(f"{database_path}.lock").resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(lock_path, "a+b")
    lock_file.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            if lock_path.stat().st_size == 0:
                lock_file.write(b"\0")
                lock_file.flush()
                lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return False

    _instance_lock_file = lock_file
    return True


def release_instance_lock() -> None:
    global _instance_lock_file
    lock_file = _instance_lock_file
    if lock_file is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    finally:
        lock_file.close()
        _instance_lock_file = None
