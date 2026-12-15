"""Bounded, process-local operational metrics for the invite-only alpha."""
from __future__ import annotations

import math
import sqlite3
import threading
from collections import defaultdict, deque


class MemberMetrics:
    def __init__(self, sample_limit: int = 1000) -> None:
        self._lock = threading.Lock()
        self._samples: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=sample_limit))
        self._counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    def record(self, operation: str, duration_ms: float, *, outcome: str = "ok", error: Exception | None = None) -> None:
        with self._lock:
            self._samples[operation].append(max(0.0, float(duration_ms)))
            self._counts[operation]["total"] += 1
            if outcome != "ok":
                self._counts[operation][outcome] += 1
            if isinstance(error, sqlite3.OperationalError) and any(word in str(error).lower() for word in ("locked", "busy")):
                self._counts[operation]["sqlite_busy"] += 1

    def record_provider(self, provider: str, duration_ms: float, status_code: int) -> None:
        if provider not in {"spotify", "lastfm", "listenbrainz", "twitch", "discord", "tmdb", "igdb", "shikimori", "music_cover", "music_art"}:
            return
        with self._lock:
            key = "provider:" + provider
            self._samples[key].append(max(0.0, float(duration_ms)))
            self._counts[key]["total"] += 1
            self._counts[key]["http_5xx"] += int(status_code >= 500)
            self._counts[key]["rate_limited"] += int(status_code == 429)

    def snapshot(self) -> dict[str, dict[str, int | float]]:
        with self._lock:
            result: dict[str, dict[str, int | float]] = {}
            for operation in set(self._samples) | set(self._counts):
                samples = sorted(self._samples[operation])
                index = max(0, math.ceil(0.95 * len(samples)) - 1)
                result[operation] = {
                    **dict(self._counts[operation]),
                    "recent_samples": len(samples),
                    "avg_ms": round(sum(samples) / len(samples), 2) if samples else 0.0,
                    "p95_ms": round(samples[index], 2) if samples else 0.0,
                }
            return result


member_metrics = MemberMetrics()
