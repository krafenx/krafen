"""Единый репозиторий таблицы `drive_vods` в `krafen.db`."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from krafen_app.repositories.db import db_lock, resolve_db_path, sqlite_connect

DRIVE_VODS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS drive_vods (
    id TEXT PRIMARY KEY,
    drive_id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    size_label TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    sort_key TEXT NOT NULL,
    folder_drive_id TEXT NOT NULL DEFAULT '',
    chat_drive_id TEXT NOT NULL DEFAULT '',
    thumb_drive_id TEXT NOT NULL DEFAULT '',
    meta_drive_id TEXT NOT NULL DEFAULT '',
    transcript_drive_id TEXT NOT NULL DEFAULT '',
    game TEXT NOT NULL DEFAULT '',
    duration_s INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT ''
);
"""

DRIVE_VODS_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("folder_drive_id", "TEXT NOT NULL DEFAULT ''"),
    ("chat_drive_id", "TEXT NOT NULL DEFAULT ''"),
    ("thumb_drive_id", "TEXT NOT NULL DEFAULT ''"),
    ("meta_drive_id", "TEXT NOT NULL DEFAULT ''"),
    ("transcript_drive_id", "TEXT NOT NULL DEFAULT ''"),
    ("game", "TEXT NOT NULL DEFAULT ''"),
    ("duration_s", "INTEGER NOT NULL DEFAULT 0"),
    ("started_at", "TEXT NOT NULL DEFAULT ''"),
)

DEFAULT_GDRIVE_SEED_FOLDER_ID = "1e417_q9s6SjcZHyqMYzbVs8OHqfY5Ifk"

DEFAULT_DRIVE_VODS: list[tuple[str, str, str, str, str, str]] = [
    ("2026-09-03_17-56", "1_SRlYEQ9E0hF1dWmoS3segy5qSAV7rG3", "мама в 16 (я) ｜ !конкурс ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "7.21 ГБ", "", "2026-09-03_17-56"),
    ("2026-09-02_12-15", "1td-vOnVhyvsT6VjzROhhdIV7asxvJImR", "ну допустим мяу ｜ !конкурс ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "12.32 ГБ", "", "2026-09-02_12-15"),
    ("2026-08-31_13-44", "1u8ZrnJPIASjUEI5EeYS1v_X7C63YnDeJ", "ну допустим мяу ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "7.48 ГБ", "", "2026-08-31_13-44"),
    ("2026-08-30_13-04", "1igadvmUfhI_XOjcmGsE_2rMaxYB7_4Be", "мяу ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "1.84 ГБ", "", "2026-08-30_13-04"),
    ("2026-08-30_01-01", "1mLVCiVyC6yBVkX-E3YJafLY7EJhGeu-k", "мяу ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "3.65 ГБ", "", "2026-08-30_01-01"),
    ("2026-08-27_17-23", "1KyokELlAV_-f703pnSjEtRpaKyWDH2mk", "щавелевый персик ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "7.5 ГБ", "", "2026-08-27_17-23"),
    ("2026-08-25_14-52", "13maPLTBIWghOtGDDhdtG5iY9MUFdeXeE", "щавелевый персик ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "13.25 ГБ", "эта запись лагающая — не исправить", "2026-08-25_14-52"),
    ("2026-08-23_11-50", "1QPUp9NYaHEdvS8P-cndGpks1LivR-YkP", "щавелевый персик ｜ 2К ДОНАТ И ОФФАЮ КОМПЬЮТЕР ✌ (БЕЗ ШУТОК) ｜ биб боб", "17.27 ГБ", "", "2026-08-23_11-50"),
]


def _upsert_drive_vod_row(conn: sqlite3.Connection, row_data: dict[str, Any]) -> None:
    """Вставляет или обновляет запись VOD, удаляя дубли с тем же `drive_id` под другим `id`."""
    conn.execute(
        "DELETE FROM drive_vods WHERE drive_id = ? AND id != ?",
        (row_data["drive_id"], row_data["id"]),
    )
    conn.execute(
        """
        INSERT INTO drive_vods (
            id, drive_id, title, size_label, note, sort_key,
            folder_drive_id, chat_drive_id, thumb_drive_id, meta_drive_id, transcript_drive_id,
            game, duration_s, started_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            drive_id = excluded.drive_id,
            title = excluded.title,
            size_label = CASE WHEN excluded.size_label != '' THEN excluded.size_label ELSE drive_vods.size_label END,
            note = CASE WHEN drive_vods.note != '' AND excluded.note = '' THEN drive_vods.note ELSE excluded.note END,
            sort_key = excluded.sort_key,
            folder_drive_id = excluded.folder_drive_id,
            chat_drive_id = excluded.chat_drive_id,
            thumb_drive_id = excluded.thumb_drive_id,
            meta_drive_id = excluded.meta_drive_id,
            transcript_drive_id = excluded.transcript_drive_id,
            game = excluded.game,
            duration_s = CASE WHEN excluded.duration_s > 0 THEN excluded.duration_s ELSE drive_vods.duration_s END,
            started_at = CASE WHEN excluded.started_at != '' THEN excluded.started_at ELSE drive_vods.started_at END
        """,
        (
            row_data["id"],
            row_data["drive_id"],
            row_data["title"],
            row_data.get("size_label", ""),
            row_data.get("note", ""),
            row_data["sort_key"],
            row_data.get("folder_drive_id", ""),
            row_data.get("chat_drive_id", ""),
            row_data.get("thumb_drive_id", ""),
            row_data.get("meta_drive_id", ""),
            row_data.get("transcript_drive_id", ""),
            row_data.get("game", ""),
            int(row_data.get("duration_s") or 0),
            row_data.get("started_at", ""),
        ),
    )


class VodRepository:
    """Единственный владелец SQL-операций с таблицей `drive_vods` в `krafen.db`."""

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

    def init_schema_and_seed(self, *, gdrive_folder_id: str = "") -> None:
        """Создаёт таблицу `drive_vods`, домигрирует колонки и сидирует стартовый список при пустой таблице."""
        with self._lock, self._connect() as conn:
            conn.executescript(DRIVE_VODS_SCHEMA_SQL)
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(drive_vods)").fetchall()
            }
            for col_name, col_ddl in DRIVE_VODS_EXTRA_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE drive_vods ADD COLUMN {col_name} {col_ddl}")

            drive_count = conn.execute("SELECT COUNT(*) AS cnt FROM drive_vods").fetchone()["cnt"]
            if drive_count == 0 and gdrive_folder_id == DEFAULT_GDRIVE_SEED_FOLDER_ID:
                conn.executemany(
                    "INSERT OR IGNORE INTO drive_vods (id, drive_id, title, size_label, note, sort_key) VALUES (?, ?, ?, ?, ?, ?)",
                    DEFAULT_DRIVE_VODS,
                )

    def list_all(self) -> list[dict[str, Any]]:
        """Возвращает все записи `drive_vods` в порядке убывания `sort_key`."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM drive_vods ORDER BY sort_key DESC").fetchall()
            return [dict(r) for r in rows]

    def list_folder_indexed(self) -> dict[str, dict[str, Any]]:
        """Возвращает индекс VOD по непустому `folder_drive_id` для инкрементальной синхронизации."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM drive_vods WHERE folder_drive_id != ''").fetchall()
            return {str(r["folder_drive_id"]): dict(r) for r in rows}

    def get_by_id(self, vod_id: str) -> dict[str, Any] | None:
        """Возвращает запись VOD по идентификатору или `None`."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM drive_vods WHERE id = ?", (vod_id,)).fetchone()
            return dict(row) if row else None

    def get_drive_id(self, vod_id: str) -> str | None:
        """Возвращает Google Drive file id видео по идентификатору VOD или `None`."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT drive_id FROM drive_vods WHERE id = ?", (vod_id,)).fetchone()
            return str(row["drive_id"]) if row and row["drive_id"] else None

    def upsert(self, row_data: dict[str, Any]) -> None:
        """Создаёт или обновляет одну запись VOD в транзакции."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _upsert_drive_vod_row(conn, row_data)
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def delete_by_id(self, vod_id: str) -> bool:
        """Удаляет запись VOD по `id` и возвращает признак удаления."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute("DELETE FROM drive_vods WHERE id = ?", (vod_id,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def apply_sync_batch(
        self,
        prepared_rows: Sequence[dict[str, Any]],
        *,
        delete_ids: Sequence[str] = (),
    ) -> None:
        """Атомарно применяет пакет обновлений и удалений по результатам синхронизации с Google Drive."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for row_data in prepared_rows:
                    _upsert_drive_vod_row(conn, row_data)
                for vod_id in delete_ids:
                    conn.execute("DELETE FROM drive_vods WHERE id = ?", (vod_id,))
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def list_wrapped_rows(self) -> list[dict[str, Any]]:
        """Считывает метаданные VOD для расчёта статистики Wrapped."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT id, title, game, duration_s, started_at FROM drive_vods").fetchall()
            return [dict(r) for r in rows]
