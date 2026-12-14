"""Потокобезопасный in-memory кэш ответов внешних API (TMDB, IGDB, Shikimori, Twitch, Spotify, Last.fm, Discord)."""

from __future__ import annotations

from collections import OrderedDict
import threading
import time
from collections.abc import Callable
from typing import Any


class ApiCache:
    """Единый владелец TTL-кэша внешних интеграций с конкурентной инвалидацией."""

    def __init__(
        self,
        *,
        max_entries: int = 512,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[float, int, dict[str, Any]]] = OrderedDict()

    def get(self, key: str) -> tuple[int, dict[str, Any]] | None:
        """Возвращает `(status, payload)`, если запись существует и не истекла."""
        now = self._now_fn()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            exp, status, payload = entry
            if exp <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return status, payload

    def set(self, key: str, ttl: float, status: int, payload: dict[str, Any]) -> None:
        """Сохраняет ответ в кэш на `ttl` секунд, вытесняя давно не использованные записи."""
        now = self._now_fn()
        with self._lock:
            if ttl <= 0:
                self._entries.pop(key, None)
                return
            self._entries[key] = (now + float(ttl), int(status), payload)
            self._entries.move_to_end(key)
            if len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, *keys: str) -> int:
        """Удаляет конкретные ключи из кэша и возвращает число удалённых записей."""
        if not keys:
            return 0
        removed = 0
        with self._lock:
            for key in keys:
                if self._entries.pop(key, None) is not None:
                    removed += 1
        return removed

    def clear(self) -> int:
        """Полностью очищает кэш и возвращает число удалённых записей."""
        with self._lock:
            removed = len(self._entries)
            self._entries.clear()
            return removed

    def count_active(self) -> int:
        """Возвращает количество непросроченных записей на текущий момент."""
        now = self._now_fn()
        with self._lock:
            for key in [k for k, entry in self._entries.items() if entry[0] <= now]:
                del self._entries[key]
            return len(self._entries)
