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
