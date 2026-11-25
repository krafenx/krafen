"""Репозиторий key-value хранилища и секретов в auth.db."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from krafen_app.repositories.db import db_lock, resolve_db_path, sqlite_connect


class KVRepository:
    """Инкапсулирует SQL-операции над таблицей `kv` в `auth.db`."""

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
