"""Репозиторий базы analytics.db: телеметрия трафика, уникальные посетители, VOD и аудит."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from krafen_app.repositories.db import analytics_db_lock, resolve_db_path, sqlite_connect

ANALYTICS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_traffic (
    day TEXT PRIMARY KEY,
    views INTEGER NOT NULL DEFAULT 0,
    api_hits INTEGER NOT NULL DEFAULT 0,
    bot_hits INTEGER NOT NULL DEFAULT 0,
    vod_plays INTEGER NOT NULL DEFAULT 0,
    vod_downloads INTEGER NOT NULL DEFAULT 0,
    bytes_sent INTEGER NOT NULL DEFAULT 0,
    status_2xx INTEGER NOT NULL DEFAULT 0,
    status_3xx INTEGER NOT NULL DEFAULT 0,
    status_4xx INTEGER NOT NULL DEFAULT 0,
    status_5xx INTEGER NOT NULL DEFAULT 0,
    blocked_hits INTEGER NOT NULL DEFAULT 0,
    latency_sum_ms REAL NOT NULL DEFAULT 0,
    req_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS hourly_traffic (
    hour_bucket INTEGER PRIMARY KEY,
    views INTEGER NOT NULL DEFAULT 0,
    api_hits INTEGER NOT NULL DEFAULT 0,
    vod_plays INTEGER NOT NULL DEFAULT 0,
    bytes_sent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS daily_visitors (
    day TEXT NOT NULL,
    vhash TEXT NOT NULL,
    first_ts INTEGER NOT NULL,
    last_ts INTEGER NOT NULL,
    hits INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (day, vhash)
);

CREATE TABLE IF NOT EXISTS hourly_visitors (
    hour_bucket INTEGER NOT NULL,
    vhash TEXT NOT NULL,
    PRIMARY KEY (hour_bucket, vhash)
);

CREATE TABLE IF NOT EXISTS page_stats (
    day TEXT NOT NULL,
    page TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, page)
);

CREATE TABLE IF NOT EXISTS referrer_stats (
    day TEXT NOT NULL,
    source TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, source)
);

CREATE TABLE IF NOT EXISTS device_stats (
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, kind, name)
);

CREATE TABLE IF NOT EXISTS artwork_stats (
    day TEXT NOT NULL,
    metric TEXT NOT NULL,
    total INTEGER NOT NULL,
    PRIMARY KEY (day, metric)
);

CREATE TABLE IF NOT EXISTS vod_analytics (
    vod_id TEXT PRIMARY KEY,
    plays INTEGER NOT NULL DEFAULT 0,
    downloads INTEGER NOT NULL DEFAULT 0,
    chat_loads INTEGER NOT NULL DEFAULT 0,
    bytes_streamed INTEGER NOT NULL DEFAULT 0,
    last_played_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS admin_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    ip TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
"""

ANALYTICS_DATA_TABLES = (
    "daily_traffic",
    "hourly_traffic",
    "daily_visitors",
    "hourly_visitors",
    "page_stats",
    "referrer_stats",
    "device_stats",
    "artwork_stats",
    "vod_analytics",
)


class AnalyticsRepository:
    """Инкапсулирует все SQL-операции над `analytics.db` без возврата `sqlite3.Row`."""

    def __init__(
        self,
        analytics_db_path: Path | Callable[[], Path],
        *,
        lock: threading.Lock = analytics_db_lock,
    ) -> None:
        self._analytics_db_path = analytics_db_path
        self._lock = lock

    def _connect(self):
        return sqlite_connect(resolve_db_path(self._analytics_db_path), restrict_permissions=True)

    def init_schema(self) -> None:
        """Создаёт таблицы `analytics.db`, сохраняя существующую схему и данные."""
        with self._lock, self._connect() as conn:
            conn.executescript(ANALYTICS_SCHEMA_SQL)
            # Historical 5xx totals have no route information. Preserve them separately.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(daily_traffic)")}
                if "legacy_5xx" not in columns:
                    conn.execute("ALTER TABLE daily_traffic RENAME COLUMN status_5xx TO legacy_5xx")
                    for name in ("status_5xx", "spotify_5xx", "lastfm_5xx", "listenbrainz_5xx", "covers_5xx"):
                        conn.execute(f"ALTER TABLE daily_traffic ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")

    def flush_aggregates(
        self,
        *,
        daily: dict[str, list[float | int]],
        hourly: dict[int, list[int]],
        visitors: dict[tuple[str, str], list[int]],
        hourly_visitors: list[tuple[int, str]],
        pages: dict[tuple[str, str], int],
        referrers: dict[tuple[str, str], int],
        devices: dict[tuple[str, str, str], int],
        vods: dict[str, list[int]],
        artwork: dict[tuple[str, str], int] | None = None,
        prune_hourly_before: int | None = None,
        prune_hourly_visitors_before: int | None = None,
        prune_daily_visitors_before: str | None = None,
    ) -> None:
        """Атомарно сбрасывает накопленные метрики и очищает устаревшие корзины."""
        if (
            not daily
            and not hourly
            and not visitors
            and not hourly_visitors
            and not pages
            and not referrers
            and not devices
            and not artwork
            and not vods
            and prune_hourly_before is None
            and prune_hourly_visitors_before is None
            and prune_daily_visitors_before is None
        ):
            return

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for day, vals in daily.items():
                    conn.execute(
                        """
                        INSERT INTO daily_traffic (
                            day, views, api_hits, bot_hits, vod_plays, vod_downloads, bytes_sent,
                            status_2xx, status_3xx, status_4xx, status_5xx, blocked_hits, latency_sum_ms, req_count,
                            spotify_5xx, lastfm_5xx, listenbrainz_5xx, covers_5xx
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(day) DO UPDATE SET
                            views = views + excluded.views,
                            api_hits = api_hits + excluded.api_hits,
                            bot_hits = bot_hits + excluded.bot_hits,
                            vod_plays = vod_plays + excluded.vod_plays,
                            vod_downloads = vod_downloads + excluded.vod_downloads,
                            bytes_sent = bytes_sent + excluded.bytes_sent,
                            status_2xx = status_2xx + excluded.status_2xx,
                            status_3xx = status_3xx + excluded.status_3xx,
                            status_4xx = status_4xx + excluded.status_4xx,
                            status_5xx = status_5xx + excluded.status_5xx,
                            spotify_5xx = spotify_5xx + excluded.spotify_5xx,
                            lastfm_5xx = lastfm_5xx + excluded.lastfm_5xx,
                            listenbrainz_5xx = listenbrainz_5xx + excluded.listenbrainz_5xx,
                            covers_5xx = covers_5xx + excluded.covers_5xx,
                            blocked_hits = blocked_hits + excluded.blocked_hits,
                            latency_sum_ms = latency_sum_ms + excluded.latency_sum_ms,
                            req_count = req_count + excluded.req_count
                        """,
                        (day, *vals),
                    )

                for hbucket, hvals in hourly.items():
                    conn.execute(
                        """
                        INSERT INTO hourly_traffic (hour_bucket, views, api_hits, vod_plays, bytes_sent)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(hour_bucket) DO UPDATE SET
                            views = views + excluded.views,
                            api_hits = api_hits + excluded.api_hits,
                            vod_plays = vod_plays + excluded.vod_plays,
                            bytes_sent = bytes_sent + excluded.bytes_sent
                        """,
                        (hbucket, *hvals),
                    )

                for (day, vhash), vvals in visitors.items():
                    conn.execute(
                        """
                        INSERT INTO daily_visitors (day, vhash, first_ts, last_ts, hits)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(day, vhash) DO UPDATE SET
                            last_ts = MAX(last_ts, excluded.last_ts),
                            hits = hits + excluded.hits
                        """,
                        (day, vhash, vvals[0], vvals[1], vvals[2]),
                    )

                if hourly_visitors:
                    conn.executemany(
                        "INSERT OR IGNORE INTO hourly_visitors (hour_bucket, vhash) VALUES (?, ?)",
                        hourly_visitors,
                    )

                for (day, page), cnt in pages.items():
                    conn.execute(
                        """
                        INSERT INTO page_stats (day, page, views) VALUES (?, ?, ?)
                        ON CONFLICT(day, page) DO UPDATE SET views = views + excluded.views
                        """,
                        (day, page, cnt),
                    )

                for (day, src), cnt in referrers.items():
                    conn.execute(
                        """
                        INSERT INTO referrer_stats (day, source, views) VALUES (?, ?, ?)
                        ON CONFLICT(day, source) DO UPDATE SET views = views + excluded.views
                        """,
                        (day, src, cnt),
                    )

                for (day, kind, name), cnt in devices.items():
                    conn.execute(
                        """
                        INSERT INTO device_stats (day, kind, name, views) VALUES (?, ?, ?, ?)
                        ON CONFLICT(day, kind, name) DO UPDATE SET views = views + excluded.views
                        """,
                        (day, kind, name, cnt),
                    )

                if artwork:
                    conn.executemany(
                        """INSERT INTO artwork_stats(day,metric,total) VALUES (?,?,?)
                           ON CONFLICT(day,metric) DO UPDATE SET total=total+excluded.total""",
                        [(day, key, value) for (day, key), value in artwork.items()],
                    )

                for vod_id, vvals in vods.items():
                    conn.execute(
                        """
                        INSERT INTO vod_analytics (vod_id, plays, downloads, chat_loads, bytes_streamed, last_played_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(vod_id) DO UPDATE SET
                            plays = plays + excluded.plays,
                            downloads = downloads + excluded.downloads,
                            chat_loads = chat_loads + excluded.chat_loads,
                            bytes_streamed = bytes_streamed + excluded.bytes_streamed,
                            last_played_at = MAX(last_played_at, excluded.last_played_at)
                        """,
                        (vod_id, vvals[0], vvals[1], vvals[2], vvals[3], vvals[4]),
                    )

                if prune_hourly_before is not None:
                    conn.execute("DELETE FROM hourly_traffic WHERE hour_bucket < ?", (prune_hourly_before,))
                if prune_hourly_visitors_before is not None:
                    conn.execute("DELETE FROM hourly_visitors WHERE hour_bucket < ?", (prune_hourly_visitors_before,))
                if prune_daily_visitors_before is not None:
                    conn.execute("DELETE FROM daily_visitors WHERE day < ?", (prune_daily_visitors_before,))

                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise

    def record_admin_audit(
        self,
        *,
        action: str,
        status: str,
        ip: str,
        detail: str = "",
        ts: int | None = None,
        keep_last: int = 500,
    ) -> None:
        """Записывает событие аудита администратора и обрезает журнал до `keep_last` строк."""
        now_i = int(time.time()) if ts is None else int(ts)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO admin_audit_log (ts, action, status, ip, detail) VALUES (?, ?, ?, ?, ?)",
                    (now_i, action, status, ip, detail),
                )
                if keep_last > 0:
                    conn.execute(
                        "DELETE FROM admin_audit_log WHERE id NOT IN (SELECT id FROM admin_audit_log ORDER BY id DESC LIMIT ?)",
                        (int(keep_last),),
                    )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise

    def read_audit_log(self, *, limit: int = 60) -> list[dict[str, Any]]:
        """Возвращает последние записи `admin_audit_log` в виде обычных словарей."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, action, status, ip, detail FROM admin_audit_log ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def read_vod_stats(self) -> dict[str, dict[str, Any]]:
        """Возвращает агрегаты просмотров и трафика VOD по `vod_id`."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM vod_analytics").fetchall()
            return {str(r["vod_id"]): dict(r) for r in rows}

    def read_overview_aggregates(
        self,
        *,
        today_ymd: str,
        start_ymd: str,
        start_hbucket: int,
        audit_limit: int = 60,
    ) -> dict[str, Any]:
        """Считывает агрегированную статистику посещений, устройств, VOD и аудита."""
        with self._lock, self._connect() as aconn:
            today_row_raw = aconn.execute("SELECT * FROM daily_traffic WHERE day = ?", (today_ymd,)).fetchone()
            today_uniques = int(
                aconn.execute("SELECT COUNT(*) AS c FROM daily_visitors WHERE day = ?", (today_ymd,)).fetchone()["c"]
            )
            period_uniques = int(
                aconn.execute(
                    "SELECT COUNT(DISTINCT vhash) AS c FROM daily_visitors WHERE day >= ?",
                    (start_ymd,),
                ).fetchone()["c"]
            )
            all_uniques = int(aconn.execute("SELECT COUNT(DISTINCT vhash) AS c FROM daily_visitors").fetchone()["c"])

            period_sum_raw = aconn.execute(
                """
                SELECT
                    COALESCE(SUM(views), 0) AS views,
                    COALESCE(SUM(api_hits), 0) AS api_hits,
                    COALESCE(SUM(bot_hits), 0) AS bot_hits,
                    COALESCE(SUM(vod_plays), 0) AS vod_plays,
                    COALESCE(SUM(vod_downloads), 0) AS vod_downloads,
                    COALESCE(SUM(bytes_sent), 0) AS bytes_sent,
                    COALESCE(SUM(status_2xx), 0) AS s2xx,
                    COALESCE(SUM(status_3xx), 0) AS s3xx,
                    COALESCE(SUM(status_4xx), 0) AS s4xx,
                    COALESCE(SUM(status_5xx), 0) AS s5xx,
                    SUM(legacy_5xx) AS legacy_5xx,
                    SUM(spotify_5xx) AS spotify_5xx,
                    SUM(lastfm_5xx) AS lastfm_5xx,
                    SUM(listenbrainz_5xx) AS listenbrainz_5xx,
                    SUM(covers_5xx) AS covers_5xx,
                    COALESCE(SUM(blocked_hits), 0) AS blocked_hits,
                    COALESCE(SUM(latency_sum_ms), 0.0) AS lat_sum,
                    COALESCE(SUM(req_count), 0) AS req_cnt
                FROM daily_traffic WHERE day >= ?
                """,
                (start_ymd,),
            ).fetchone()

            all_sum_raw = aconn.execute(
                """
                SELECT
                    COALESCE(SUM(views), 0) AS views,
                    COALESCE(SUM(api_hits), 0) AS api_hits,
                    COALESCE(SUM(bot_hits), 0) AS bot_hits,
                    COALESCE(SUM(vod_plays), 0) AS vod_plays,
                    COALESCE(SUM(vod_downloads), 0) AS vod_downloads,
                    COALESCE(SUM(bytes_sent), 0) AS bytes_sent,
                    COALESCE(SUM(blocked_hits), 0) AS blocked_hits
                FROM daily_traffic
                """
            ).fetchone()

            daily_map = {
                str(r["day"]): dict(r)
                for r in aconn.execute("SELECT * FROM daily_traffic WHERE day >= ?", (start_ymd,)).fetchall()
            }
            daily_uniq_map = {
                str(r["day"]): int(r["c"])
                for r in aconn.execute(
                    "SELECT day, COUNT(*) AS c FROM daily_visitors WHERE day >= ? GROUP BY day",
                    (start_ymd,),
                ).fetchall()
            }

            hourly_map = {
                int(r["hour_bucket"]): dict(r)
                for r in aconn.execute(
                    "SELECT * FROM hourly_traffic WHERE hour_bucket >= ?",
                    (start_hbucket,),
                ).fetchall()
            }
            hourly_uniq_map = {
                int(r["hour_bucket"]): int(r["c"])
                for r in aconn.execute(
                    "SELECT hour_bucket, COUNT(*) AS c FROM hourly_visitors WHERE hour_bucket >= ? GROUP BY hour_bucket",
                    (start_hbucket,),
                ).fetchall()
            }

            page_rows = [
                {"page": str(r["page"]), "v": int(r["v"] or 0)}
                for r in aconn.execute(
                    "SELECT page, SUM(views) AS v FROM page_stats WHERE day >= ? GROUP BY page ORDER BY v DESC",
                    (start_ymd,),
                ).fetchall()
            ]
            ref_rows = [
                {"source": str(r["source"]), "v": int(r["v"] or 0)}
                for r in aconn.execute(
                    "SELECT source, SUM(views) AS v FROM referrer_stats WHERE day >= ? GROUP BY source ORDER BY v DESC LIMIT 10",
                    (start_ymd,),
                ).fetchall()
            ]
            dev_rows = [
                {"kind": str(r["kind"]), "name": str(r["name"]), "v": int(r["v"] or 0)}
                for r in aconn.execute(
                    "SELECT kind, name, SUM(views) AS v FROM device_stats WHERE day >= ? GROUP BY kind, name ORDER BY v DESC",
                    (start_ymd,),
                ).fetchall()
            ]
            vod_stat_map = {
                str(r["vod_id"]): dict(r)
                for r in aconn.execute("SELECT * FROM vod_analytics").fetchall()
            }
            audit_rows = [
                dict(r)
                for r in aconn.execute(
                    "SELECT id, ts, action, status, ip, detail FROM admin_audit_log ORDER BY id DESC LIMIT ?",
                    (max(1, int(audit_limit)),),
                ).fetchall()
            ]

            return {
                "today_row": dict(today_row_raw) if today_row_raw is not None else None,
                "today_uniques": today_uniques,
                "period_uniques": period_uniques,
                "all_uniques": all_uniques,
                "period_sum": dict(period_sum_raw) if period_sum_raw is not None else {},
                "all_sum": dict(all_sum_raw) if all_sum_raw is not None else {},
                "daily_map": daily_map,
                "daily_uniq_map": daily_uniq_map,
                "hourly_map": hourly_map,
                "hourly_uniq_map": hourly_uniq_map,
                "page_rows": page_rows,
                "ref_rows": ref_rows,
                "dev_rows": dev_rows,
                "artwork": {r["metric"]: int(r["total"]) for r in aconn.execute(
                    "SELECT metric, SUM(total) AS total FROM artwork_stats WHERE day >= ? GROUP BY metric",
                    (start_ymd,),
                )},
                "vod_stat_map": vod_stat_map,
                "audit_rows": audit_rows,
            }

    def clear_analytics_tables(self) -> None:
        """Очищает таблицы статистики и посещений в транзакции, не затрагивая аудит."""
        with self._lock, self._connect() as aconn:
            aconn.execute("BEGIN IMMEDIATE")
            try:
                for tbl in ANALYTICS_DATA_TABLES:
                    aconn.execute(f"DELETE FROM {tbl}")
                aconn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(Exception):
                    aconn.execute("ROLLBACK")
                raise
