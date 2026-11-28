"""Репозиторий таблиц авторизации в auth.db: revoked_sessions и push_subscriptions."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

from krafen_app.repositories.db import db_lock, resolve_db_path, sqlite_connect


class PushSubscriptionRecord(TypedDict):
    endpoint: str
    p256dh: str
    auth: str
    channels: list[str]


def _parse_channels(raw_json: Any) -> list[str]:
    try:
        parsed = json.loads(raw_json or "[]")
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(ch) for ch in parsed if isinstance(ch, str)]


class AuthRepository:
    """Инкапсулирует SQL-операции над `revoked_sessions` и `push_subscriptions` в `auth.db`."""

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

    def init_schema(self, *, now: int | None = None) -> None:
        """Создаёт таблицы `push_subscriptions` и `revoked_sessions` и удаляет истёкшие отзывы."""
        ts = int(time.time()) if now is None else int(now)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    endpoint TEXT PRIMARY KEY,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    channels_json TEXT NOT NULL DEFAULT '["krafen"]',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS revoked_sessions (
                    nonce TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                )
                """
            )
            conn.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (ts,))

    # ---------- Отозванные сессии ----------

    def load_active_revoked_sessions(self, now: int) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT nonce, expires_at FROM revoked_sessions WHERE expires_at > ?",
                (now,),
            ).fetchall()
            return {str(r["nonce"]): int(r["expires_at"]) for r in rows}

    def save_revoked_session(self, nonce: str, expires_at: int, now: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT OR REPLACE INTO revoked_sessions (nonce, expires_at) VALUES (?, ?)",
                (nonce, expires_at),
            )

    # ---------- Web Push подписки ----------

    def count_push_subscriptions(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()
            return int(row[0] or 0) if row else 0

    def get_push_subscription_channels(self, endpoint: str) -> list[str] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT channels_json FROM push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            ).fetchone()
            if not row:
                return None
            return _parse_channels(row["channels_json"])

    def subscribe_push(
        self,
        endpoint: str,
        p256dh: str,
        auth_key: str,
        channel: str,
        *,
        max_subscriptions: int = 5000,
        now: int | None = None,
    ) -> tuple[bool, list[str]]:
        """Добавляет канал в подписку или создаёт новую. Возвращает (ok, channels)."""
        ts = int(time.time()) if now is None else now
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] or 0)
            existing = conn.execute(
                "SELECT channels_json FROM push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            ).fetchone()
            if not existing and total >= max_subscriptions:
                return False, []
            channels = _parse_channels(existing["channels_json"]) if existing else []
            if channel not in channels:
                channels.append(channel)
            c_json = json.dumps(channels, ensure_ascii=False, separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO push_subscriptions (endpoint, p256dh, auth, channels_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    channels_json = excluded.channels_json,
                    updated_at = excluded.updated_at
                """,
                (endpoint, p256dh, auth_key, c_json, ts, ts),
            )
            return True, channels

    def unsubscribe_push(self, endpoint: str, channel: str = "") -> None:
        with self._lock, self._connect() as conn:
            if not channel:
                conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
                return
            row = conn.execute(
                "SELECT channels_json FROM push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            ).fetchone()
            if not row:
                return
            channels = [c for c in _parse_channels(row["channels_json"]) if c != channel]
            if channels:
                conn.execute(
                    "UPDATE push_subscriptions SET channels_json = ?, updated_at = ? WHERE endpoint = ?",
                    (json.dumps(channels, separators=(",", ":")), int(time.time()), endpoint),
                )
            else:
                conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def list_push_subscriptions(self) -> list[PushSubscriptionRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT endpoint, p256dh, auth, channels_json FROM push_subscriptions"
            ).fetchall()
            return [
                {
                    "endpoint": str(r["endpoint"]),
                    "p256dh": str(r["p256dh"]),
                    "auth": str(r["auth"]),
                    "channels": _parse_channels(r["channels_json"]),
                }
                for r in rows
            ]

    def delete_push_subscriptions(self, endpoints: list[str]) -> None:
        if not endpoints:
            return
        with self._lock, self._connect() as conn:
            conn.executemany(
                "DELETE FROM push_subscriptions WHERE endpoint = ?",
                [(ep,) for ep in endpoints],
            )
