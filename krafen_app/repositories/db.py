"""Подключения к SQLite-базам и разделяемые примитивы синхронизации."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

db_lock = threading.Lock()
analytics_db_lock = threading.Lock()


def resolve_db_path(target: Path | Callable[[], Path]) -> Path:
    """Разрешает статический путь или поставщик пути к файлу БД."""
    return target() if callable(target) else target


@contextlib.contextmanager
def sqlite_connect(
    path: Path,
    *,
    timeout: float = 15.0,
    restrict_permissions: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Открывает SQLite-соединение с WAL, Row-фабрикой и автозакрытием."""
    is_new = restrict_permissions and not path.exists()
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    if is_new:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    try:
        yield conn
    finally:
        conn.close()


def verify_sqlite_file(path: Path) -> bool:
    """Проверяет целостность SQLite-файла без изменения данных."""
    if not path.is_file() or path.stat().st_size < 100:
        return False
    try:
        with path.open("rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return False
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            row = conn.execute("PRAGMA quick_check(1)").fetchone()
            return bool(row and str(row[0]).lower() == "ok")
        finally:
            conn.close()
    except Exception:
        return False
