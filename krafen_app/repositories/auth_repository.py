"""Репозиторий базы auth.db: kv, токены, отозванные сессии и Web Push подписки."""

from __future__ import annotations

import json
import secrets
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
    """Инкапсулирует все SQL-операции над `auth.db` без возврата `sqlite3.Row`."""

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

    # ---------- Инициализация схемы и миграция ----------

    def init_schema_and_migrate(self, data_dir: Path, *, now: int | None = None) -> None:
        ts = int(time.time()) if now is None else now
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

    # ---------- KV и токены ----------

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value_json FROM kv WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

    def kv_set(self, key: str, value: Any) -> None:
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
        stored = self.kv_get("session_secret")
        if isinstance(stored, str) and len(stored) >= 32:
            return stored
        generated = secrets.token_hex(32)
        self.kv_set("session_secret", generated)
        return generated

    def read_tokens(self) -> dict[str, Any]:
        val = self.kv_get("tokens", {})
        return val if isinstance(val, dict) else {}

    def write_tokens(self, value: dict[str, Any]) -> None:
        self.kv_set("tokens", value)

    def read_vod_overrides(self) -> dict[str, dict[str, Any]]:
        val = self.kv_get("vod_overrides", {})
        return val if isinstance(val, dict) else {}

    def write_vod_overrides(self, overrides: dict[str, dict[str, Any]]) -> None:
        self.kv_set("vod_overrides", overrides)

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
