"""Репозиторий таблицы suggestions в krafen.db."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from krafen_app.repositories.collections_repository import replace_collection, select_collection_items
from krafen_app.repositories.db import db_lock, resolve_db_path, sqlite_connect


class SuggestionsRepository:
    """Инкапсулирует все SQL-операции над таблицей `suggestions` без возврата `sqlite3.Row`."""

    def __init__(
        self,
        db_path: Path | Callable[[], Path],
        *,
        lock: threading.Lock = db_lock,
    ) -> None:
        self._db_path = db_path
        self._lock = lock

    def _connect(self):
        return sqlite_connect(resolve_db_path(self._db_path))

    def create(
        self,
        *,
        kind: str,
        ext_id: str,
        title: str,
        title_ru: str,
        year: str,
        media_type: str,
        image: str,
        note: str,
        author: str,
        link: str,
        created_at: int | None = None,
    ) -> int:
        """Создаёт новое предложение зрителя со статусом `pending` и возвращает его ID."""
        now_i = int(time.time()) if created_at is None else int(created_at)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO suggestions (kind, ext_id, title, title_ru, year, media_type, image, note, author, link, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (kind, ext_id, title, title_ru, year, media_type, image, note, author, link, now_i),
                )
                sug_id = int(cur.lastrowid or 0)
                conn.execute("COMMIT")
                return sug_id
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def list_pending(self, *, limit: int = 60) -> list[dict[str, Any]]:
        """Возвращает ожидающие предложения от новых к старым."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM suggestions WHERE status = 'pending' ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_all(self, *, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Возвращает предложения с опциональной фильтрацией по статусу."""
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM suggestions WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM suggestions ORDER BY id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_by_id(self, sug_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM suggestions WHERE id = ?", (int(sug_id),)).fetchone()
            return dict(row) if row is not None else None

    def resolve(
        self, sug_id: int, new_status: str, *, owner: str = "", collection: str = "",
        prepare: Callable[[list[dict[str, Any]]], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any] | None:
        """Атомарно переводит предложение в `accepted` или `rejected` и возвращает запись."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM suggestions WHERE id = ?", (int(sug_id),)).fetchone()
                if row is None or row["status"] != "pending":
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    return None
                sug = dict(row)
                if prepare is not None:
                    items = select_collection_items(conn, collection, owner)
                    item = prepare(items)
                    if item is not None:
                        replace_collection(conn, collection, [item, *items], owner, int(time.time()))
                conn.execute(
                    "UPDATE suggestions SET status = ? WHERE id = ?",
                    (new_status, int(sug_id)),
                )
                conn.execute("COMMIT")
                sug["status"] = new_status
                return sug
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
