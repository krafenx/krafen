"""Ограничение частоты запросов (sliding window rate limiting) и защита от перебора пароля."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from fastapi import HTTPException

from krafen_app.config import DEFAULT_PROFILE


class RateLimiter:
    """Потокобезопасный in-memory ограничитель запросов с вытеснением устаревших корзин."""

    def __init__(
        self,
        *,
        max_buckets: int = 4096,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._max_buckets = max_buckets
        self._now_fn = now_fn
        self.lock = threading.Lock()
        self.buckets: dict[str, list[float]] = {}

    def prune_locked(self, now: float, max_age: float = 300.0) -> None:
        if len(self.buckets) > 2048:
            cutoff = now - max_age
            stale = [k for k, v in self.buckets.items() if not v or v[-1] <= cutoff]
            for k in stale:
                self.buckets.pop(k, None)
        if len(self.buckets) >= self._max_buckets:
            # Защита памяти при массовом переборе ключей: вытесняем самые старые корзины
            by_age = sorted(self.buckets.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)
            for k, _ in by_age[:1024]:
                self.buckets.pop(k, None)

    def check(self, client_ip_addr: str, name: str, limit: int = 60, period: int = 60) -> None:
        key = f"{name}:{client_ip_addr}"
        now = self._now_fn()
        with self.lock:
            self.prune_locked(now, max(period, 300))
            bucket = [ts for ts in self.buckets.get(key, []) if ts > now - period]
            if len(bucket) >= limit:
                raise HTTPException(status_code=429, detail={"error": "rate_limited"})
            bucket.append(now)
            self.buckets[key] = bucket

    def check_failed_login(
        self,
        client_ip_addr: str,
        profile: str = DEFAULT_PROFILE,
        *,
        limit: int = 8,
        period: int = 300,
    ) -> None:
        ip_key = f"admin_fail_ip:{profile}:{client_ip_addr}"
        now = self._now_fn()
        with self.lock:
            ip_fails = [ts for ts in self.buckets.get(ip_key, []) if ts > now - period]
            if len(ip_fails) >= limit:
                raise HTTPException(status_code=429, detail={"error": "rate_limited"})

    def record_failed_login(
        self,
        client_ip_addr: str,
        profile: str = DEFAULT_PROFILE,
        *,
        period: int = 300,
    ) -> None:
        ip_key = f"admin_fail_ip:{profile}:{client_ip_addr}"
        now = self._now_fn()
        with self.lock:
            self.prune_locked(now, period)
            bucket = [ts for ts in self.buckets.get(ip_key, []) if ts > now - period]
            bucket.append(now)
            self.buckets[ip_key] = bucket

    def clear(self) -> None:
        with self.lock:
            self.buckets.clear()
