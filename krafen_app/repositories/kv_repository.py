"""Единый репозиторий key-value хранилища (`kv`) в `auth.db`: токены, секреты и VOD-правки."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from krafen_app.repositories.db import db_lock, resolve_db_path, sqlite_connect


class KVRepository:
    """Единственный владелец таблицы `kv` в `auth.db` (без возврата `sqlite3.Row`)."""

    def __init__(
        self,
        auth_db_path: Path | Callable[[], Path],
        *,
        lock: threading.Lock = db_lock,
    ) -> None:
        self._auth_db_path = auth_db_path
        self._lock = lock

    def _connect(self):
        return sqlite_connect(resolve_db_path(self._auth_db_path), restrict_permissions=True)

    def init_schema_and_migrate(self, data_dir: Path, *, now: int | None = None) -> None:
        """Создаёт таблицу `kv` и однократно переносит legacy `data/tokens.json`."""
        ts = int(time.time()) if now is None else int(now)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            legacy_tokens = data_dir / "tokens.json"
            if legacy_tokens.is_file():
                existing = conn.execute("SELECT 1 FROM kv WHERE key = 'tokens'").fetchone()
                if not existing:
                    try:
                        parsed = json.loads(legacy_tokens.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            conn.execute(
                                "INSERT INTO kv (key, value_json, updated_at) VALUES ('tokens', ?, ?)",
                                (json.dumps(parsed, ensure_ascii=False, separators=(",", ":")), ts),
                            )
                    except Exception:
                        pass

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value_json FROM kv WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

    def set(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, payload, now),
            )

    def get_or_create_session_secret(self) -> str:
        """Читает существующий секрет сессий из `kv` или создаёт новый 256-битный ключ."""
        stored = self.get("session_secret")
        if isinstance(stored, str) and len(stored) >= 32:
            return stored
        generated = secrets.token_hex(32)
        self.set("session_secret", generated)
        return generated

    def read_tokens(self) -> dict[str, Any]:
        val = self.get("tokens", {})
        return val if isinstance(val, dict) else {}

    def write_tokens(self, value: dict[str, Any]) -> None:
        self.set("tokens", value)

    def read_vod_overrides(self) -> dict[str, dict[str, Any]]:
        val = self.get("vod_overrides", {})
        return val if isinstance(val, dict) else {}

    def write_vod_overrides(self, overrides: dict[str, dict[str, Any]]) -> None:
        self.set("vod_overrides", overrides)

    def update_json_dict(
        self,
        key: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Атомарно (в одной блокировке и транзакции `BEGIN IMMEDIATE`) обновляет JSON-словарь в `kv`."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT value_json FROM kv WHERE key = ?", (key,)).fetchone()
                current: dict[str, Any] = {}
                if row:
                    try:
                        loaded = json.loads(row["value_json"])
                        if isinstance(loaded, dict):
                            current = {
                                str(k): (dict(v) if isinstance(v, dict) else v)
                                for k, v in loaded.items()
                            }
                    except Exception:
                        current = {}
                updated = mutator(current)
                if not isinstance(updated, dict):
                    raise ValueError(f"KV mutator for {key!r} must return a dict")
                payload = json.dumps(updated, ensure_ascii=False, separators=(",", ":"))
                now = int(time.time())
                conn.execute(
                    """
                    INSERT INTO kv (key, value_json, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (key, payload, now),
                )
                conn.execute("COMMIT")
                return updated
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def update_vod_overrides(
        self,
        mutator: Callable[[dict[str, dict[str, Any]]], dict[str, dict[str, Any]]],
    ) -> dict[str, dict[str, Any]]:
        """Атомарно обновляет словарь `vod_overrides` под единой блокировкой и транзакцией."""
        res = self.update_json_dict("vod_overrides", mutator)  # type: ignore[arg-type]
        return res

    def get_vod_thumb_sources(self) -> dict[str, str]:
        """Возвращает карту источников локальных `thumb.jpg` (`generated` / `uploaded`)."""
        val = self.get("vod_thumb_sources", {})
        if not isinstance(val, dict):
            return {}
        return {str(k): str(v) for k, v in val.items() if isinstance(k, str)}

    def set_vod_thumb_source(self, vod_id: str, source: str | None) -> None:
        """Атомарно обновляет источник локальной миниатюры для `vod_id`."""
        def _mutate(cur: dict[str, Any]) -> dict[str, Any]:
            if vod_id == "*" and source is None:
                return {}
            if source is None:
                cur.pop(vod_id, None)
            else:
                cur[vod_id] = source
            return cur

        self.update_json_dict("vod_thumb_sources", _mutate)
