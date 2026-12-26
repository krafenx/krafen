"""Тесты P1 / Среза 3: AnalyticsRepository, GeoIPService, AnalyticsService, Routes и границы модулей."""

from __future__ import annotations

import ast
import contextlib
import importlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.integrations.geoip import (
    GeoIPService,
    normalize_geoip2fast_record,
    normalize_ipinfo_record,
)
from krafen_app.repositories.analytics_repository import ANALYTICS_DATA_TABLES, AnalyticsRepository
from krafen_app.repositories.db import analytics_db_lock
from krafen_app.routes.analytics import extract_response_bytes
from krafen_app.services.analytics_service import AnalyticsService


def _fake_request(
    path: str = "/watchlist",
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    query_params: dict[str, str] | None = None,
    client_host: str = "203.0.113.10",
) -> SimpleNamespace:
    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        method=method,
        headers=headers or {},
        query_params=query_params or {},
        client=SimpleNamespace(host=client_host),
    )


class P1AnalyticsSliceTests(unittest.TestCase):
    def test_music_errors_are_separate_from_site_and_historical_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "analytics.db"
            with contextlib.closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE daily_traffic (day TEXT PRIMARY KEY, status_5xx INTEGER DEFAULT 0)")
                conn.execute("INSERT INTO daily_traffic VALUES ('2025-11-25', 7009)")
                conn.commit()
            repo = AnalyticsRepository(path)
            repo.init_schema()
            repo.init_schema()
            with contextlib.closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT legacy_5xx, status_5xx FROM daily_traffic").fetchone(), (7009, 0))

            repo = AnalyticsRepository(Path(tmp) / "events.db")
            repo.init_schema()
            now = [time.time()]
            svc = AnalyticsService(repo, secret_key_provider=lambda: "test", now_fn=lambda: now[0])
            for route in ("spotify", "spotify/callback", "lastfm", "listenbrainz", "music-art/a", "music-cover/b", "kino/search"):
                svc.record_request_telemetry(_fake_request("/api/" + route), 502, 1, 10)
            self.assertTrue(svc.flush_buffer())
            svc.record_request_telemetry(_fake_request("/api/spotify"), 503, 1, 10)
            svc.record_request_telemetry(_fake_request("/api/spotify"), 429, 1, 10)
            period = svc.get_analytics_summary()["kpis"]["period"]
            self.assertEqual(period["music_5xx"], {"spotify": 3, "lastfm": 1, "listenbrainz": 1, "covers": 2})
            self.assertEqual(period["status_5xx"], 1)
            self.assertEqual(period["status_4xx"], 1)
            self.assertEqual(period["api_hits"], 9)
            now[0] += 8 * 86400
            self.assertEqual(sum(svc.get_analytics_summary(span_days=7)["kpis"]["period"]["music_5xx"].values()), 0)

    def test_analytics_repository_schema_roundtrip_and_no_sqlite_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "analytics.db"
            # Предзаполняем исторические данные, чтобы проверить сохранение схемы и данных при init_schema()
            repo = AnalyticsRepository(db_path, lock=analytics_db_lock)
            repo.init_schema()
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO daily_traffic (day, views, req_count) VALUES ('2025-01-01', 42, 50)"
                )
                conn.commit()

            repo.init_schema()
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
            self.assertTrue(set(ANALYTICS_DATA_TABLES).issubset(tables))
            self.assertIn("admin_audit_log", tables)

            repo.flush_aggregates(
                daily={"2026-11-25": [3, 1, 0, 1, 0, 512, 3, 0, 0, 0, 0, 30.0, 4, 0, 0, 0, 0]},
                hourly={498000: [3, 1, 1, 512]},
                visitors={("2026-11-25", "vhash-1"): [100, 200, 3]},
                hourly_visitors=[(498000, "vhash-1")],
                pages={("2026-11-25", "/watchlist"): 3},
                referrers={("2026-11-25", "Twitch"): 2},
                devices={("2026-11-25", "country", "RU"): 3},
                vods={"vod-abc": [1, 0, 2, 4096, 200]},
            )
            repo.record_admin_audit(ts=1700000001, action="login", status="ok", ip="8.8.8.8", detail="unit")

            audit_rows = repo.read_audit_log(limit=10)
            self.assertEqual(len(audit_rows), 1)
            self.assertIs(type(audit_rows[0]), dict)
            self.assertEqual(audit_rows[0]["action"], "login")

            vod_stats = repo.read_vod_stats()
            self.assertIs(type(vod_stats["vod-abc"]), dict)
            self.assertEqual(vod_stats["vod-abc"]["bytes_streamed"], 4096)

            aggs = repo.read_overview_aggregates(
                today_ymd="2026-11-25",
                start_ymd="2026-11-20",
                start_hbucket=497980,
            )
            self.assertIs(type(aggs["today_row"]), dict)
            self.assertEqual(aggs["today_row"]["views"], 3)
            self.assertEqual(aggs["all_sum"]["views"], 45)  # 42 исторических + 3 новых
            self.assertEqual(aggs["today_uniques"], 1)

            repo.clear_analytics_tables()
            aggs_after = repo.read_overview_aggregates(
                today_ymd="2026-11-25",
                start_ymd="2026-11-20",
                start_hbucket=497980,
            )
            self.assertIsNone(aggs_after["today_row"])
            self.assertEqual(len(aggs_after["audit_rows"]), 1)

    def test_transaction_rollback_and_flush_recovery_without_event_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "analytics.db"
            repo = AnalyticsRepository(db_path, lock=analytics_db_lock)
            repo.init_schema()

            # 1. Ошибка транзакции на уровне репозитория не оставляет частичных записей (ROLLBACK)
            with self.assertRaises(Exception):
                repo.flush_aggregates(
                    daily={"2026-11-25": [5, 0, 0, 0, 0, 100, 5, 0, 0, 0, 0, 10.0, 5, 0, 0, 0, 0]},
                    hourly={"bad": [1, 0, 0, 10]},  # type: ignore[dict-item]
                    visitors={("2026-11-25", "vh"): "broken"},  # type: ignore[dict-item]
                    hourly_visitors=[],
                    pages={},
                    referrers={},
                    devices={},
                    vods={},
                )
            aggs = repo.read_overview_aggregates(
                today_ymd="2026-11-25",
                start_ymd="2026-11-25",
                start_hbucket=1,
            )
            self.assertIsNone(aggs["today_row"])

            # 2. Сбой SQLite при flush_buffer() возвращает снимок в буфер и дописывается на следующем flush()
            now_box = [1_764_000_000.0]
            svc = AnalyticsService(
                repo,
                secret_key_provider=lambda: "sec-key",
                now_fn=lambda: now_box[0],
            )
            req = _fake_request("/watchlist", headers={"user-agent": "Mozilla/5.0 Chrome/126.0"})
            svc.record_request_telemetry(req, 200, 12.5, 2048)
            svc.record_vod_stream_bytes("vod-retry", 1024)
            svc.record_artwork(yandex_errors=2, yandex_451=1)  # legacy: one technical failure, one restriction
            svc.record_artwork(yandex_restricted=2)

            orig_flush = repo.flush_aggregates

            def _failing_flush(**kwargs):
                raise sqlite3.OperationalError("database is locked")

            repo.flush_aggregates = _failing_flush  # type: ignore[method-assign]
            self.assertFalse(svc.flush_buffer())
            self.assertTrue(svc.buf_daily)
            self.assertIn("vod-retry", svc.buf_vods)

            repo.flush_aggregates = orig_flush  # type: ignore[method-assign]
            self.assertTrue(svc.flush_buffer())
            self.assertFalse(svc.buf_daily)
            vods = repo.read_vod_stats()
            self.assertEqual(vods["vod-retry"]["bytes_streamed"], 1024)
            period = svc.get_analytics_summary()["kpis"]["period"]
            self.assertEqual(period["artwork"], {"yandex_errors": 1, "yandex_451": 3})
            self.assertEqual(period["status_5xx"], 0)
            self.assertFalse(sum(period["music_5xx"].values()))
            now_box[0] += 15 * 86400
            self.assertEqual(svc.get_analytics_summary()["kpis"]["period"]["artwork"], {})

    def test_concurrent_writes_and_concurrent_flush_preserve_all_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "analytics.db"
            repo = AnalyticsRepository(db_path, lock=analytics_db_lock)
            repo.init_schema()
            fixed_now = 1_764_064_800.0
            svc = AnalyticsService(
                repo,
                secret_key_provider=lambda: "concurrent-secret",
                now_fn=lambda: fixed_now,
            )

            writers = 6
            per_writer = 40
            errors: list[BaseException] = []
            stop_flusher = threading.Event()

            def _writer_task(idx: int) -> None:
                try:
                    for j in range(per_writer):
                        req = _fake_request(
                            "/watchlist",
                            headers={"user-agent": "Mozilla/5.0 Chrome/126.0"},
                            client_host=f"203.0.113.{(idx * 10 + j) % 250 + 1}",
                        )
                        svc.record_request_telemetry(req, 200, 5.0, 100)
                        svc.record_vod_stream_bytes("vod-conc", 50)
                except BaseException as exc:
                    errors.append(exc)

            def _flush_task() -> None:
                try:
                    while not stop_flusher.is_set():
                        svc.flush_buffer()
                        time.sleep(0.002)
                except BaseException as exc:
                    errors.append(exc)

            flusher_threads = [threading.Thread(target=_flush_task) for _ in range(2)]
            writer_threads = [threading.Thread(target=_writer_task, args=(i,)) for i in range(writers)]
            for t in flusher_threads + writer_threads:
                t.start()
            for t in writer_threads:
                t.join()
            stop_flusher.set()
            for t in flusher_threads:
                t.join()

            self.assertTrue(svc.flush_buffer())
            self.assertEqual(errors, [])

            expected_reqs = writers * per_writer
            expected_bytes = expected_reqs * (100 + 50)
            day = time.strftime("%Y-%m-%d", time.localtime(fixed_now))
            aggs = repo.read_overview_aggregates(
                today_ymd=day,
                start_ymd=day,
                start_hbucket=int(fixed_now // 3600) - 1,
            )
            self.assertEqual(aggs["today_row"]["req_count"], expected_reqs)
            self.assertEqual(aggs["today_row"]["views"], expected_reqs)
            self.assertEqual(aggs["today_row"]["bytes_sent"], expected_bytes)
            self.assertEqual(aggs["vod_stat_map"]["vod-conc"]["bytes_streamed"], expected_reqs * 50)

    def test_geoip_provider_success_fallback_caching_and_secret_ip_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mmdb_path = Path(tmp) / "ipinfo_lite.mmdb"
            lookup_calls = {"ipinfo": 0, "fallback": 0}
            logs: list[str] = []

            class _FakeReader:
                def get(self, ip: str):
                    lookup_calls["ipinfo"] += 1
                    if ip == "8.8.8.8":
                        return {"country_code": "us", "region": "California"}
                    return None

                def close(self) -> None:
                    pass

            class _FakeMaxMind:
                def open_database(self, path: str):
                    return _FakeReader()

            class _FakeGeoFast:
                def lookup(self, ip: str):
                    lookup_calls["fallback"] += 1
                    if ip == "1.1.1.1":
                        return SimpleNamespace(country_code="DE", country_name="Germany")
                    raise RuntimeError("lookup failed for 1.2.3.4")

            # Скачивание через mock HTTP
            def _mock_http_get(url: str, **kwargs):
                class _Resp:
                    status_code = 200

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                    def iter_content(self, chunk_size: int = 65536):
                        yield b"fake-mmdb-content"

                return _Resp()

            geo = GeoIPService(
                ipinfo_db_path_provider=lambda: mmdb_path,
                ipinfo_token_provider=lambda: "secret-ipinfo-tok",
                maxminddb_module=_FakeMaxMind(),
                geoip2fast_cls=_FakeGeoFast,
                http_get=_mock_http_get,
                log_fn=logs.append,
            )
            self.assertTrue(geo.download_once())
            self.assertTrue(mmdb_path.is_file())
            self.assertTrue(geo.status()["ipinfo_last_ok"])
            lookup_calls["ipinfo"] = 0  # проверка скачанного файла сделала 1 пробный вызов

            # Нормализация и кэширование IPinfo + geoip2fast fallback
            self.assertEqual(normalize_ipinfo_record({"country_code": "ru", "region": "Moscow"}).country_code, "RU")
            self.assertEqual(normalize_geoip2fast_record(SimpleNamespace(country_code="jp")).country_code, "JP")

            self.assertEqual(geo.country_from_ip_db("8.8.8.8"), "US")
            self.assertEqual(geo.country_from_ip_db("8.8.8.8"), "US")
            self.assertEqual(lookup_calls["ipinfo"], 1)  # Повторный запрос обслужен из кэша

            # Для 1.1.1.1 IPinfo возвращает None -> срабатывает geoip2fast и тоже кэшируется
            self.assertEqual(geo.country_from_ip_db("1.1.1.1"), "DE")
            self.assertEqual(geo.country_from_ip_db("1.1.1.1"), "DE")
            self.assertEqual(lookup_calls["fallback"], 1)

            # Cloudflare trust & fallback при ошибке / недоступности провайдера
            self.assertEqual(
                geo.classify_country(
                    ip="9.9.9.9",
                    trusted_proxy=True,
                    peer_host="127.0.0.1",
                    headers={"cf-ipcountry": "fr"},
                ),
                "FR",
            )
            self.assertEqual(
                geo.classify_country(
                    ip="127.0.0.1",
                    trusted_proxy=False,
                    peer_host="127.0.0.1",
                    headers={"cf-ipcountry": "FR"},
                ),
                "LOCAL",
            )

            # Недоступные провайдеры и ошибочный HTTP не роняют сервис и не утекает токен/IP
            broken = GeoIPService(
                ipinfo_db_path_provider=lambda: Path(tmp) / "missing.mmdb",
                ipinfo_token_provider=lambda: "secret-ipinfo-tok",
                maxminddb_module=_FakeMaxMind(),
                geoip2fast_cls=None,
                http_get=lambda url, **kw: SimpleNamespace(
                    __enter__=lambda s: SimpleNamespace(status_code=503),
                    __exit__=lambda s, *a: False,
                ),
                log_fn=logs.append,
            )
            self.assertFalse(broken.download_once())
            status = broken.status()
            self.assertFalse(status["ipinfo_last_ok"])
            self.assertNotIn("secret-ipinfo-tok", status["ipinfo_last_error"])
            self.assertEqual(
                broken.classify_country(ip="4.4.4.4", trusted_proxy=False, peer_host="4.4.4.4", headers={}),
                "DIRECT",
            )
            masked = broken.mask_message("err tok=secret-ipinfo-tok ip=8.8.4.4 ipv6=2001:db8::1")
            self.assertNotIn("secret-ipinfo-tok", masked)
            self.assertNotIn("8.8.4.4", masked)
            self.assertNotIn("2001:db8::1", masked)

    def test_vod_traffic_admin_audit_and_http_contracts_via_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["DATA_DIR"] = str(Path(tmp) / "data")
            env["RECORD_DIR"] = str(Path(tmp) / "vods")
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["TWITCH_PUSH_POLL"] = "0"
            env["GDRIVE_FOLDER_ID"] = ""
            env["IPINFO_TOKEN"] = ""
            env["TELEGRAM_BOT_TOKEN"] = ""
            env["ADMIN_PASSWORD"] = "slice3-admin-pass"

            script = """
import json
from fastapi.testclient import TestClient
import server

with TestClient(server.app) as client:
    # 1. Публичные просмотры и VOD-телеметрия
    r_watch = client.get("/watchlist", headers={"user-agent": "Mozilla/5.0 Chrome/126.0"})
    r_health = client.get("/api/health")
    metric = "/api/music-art/metrics"
    origin = {"Origin": "http://testserver"}
    event = {"source": "catalog", "ms": 123, "fallback": True}
    assert client.post(metric, json=event, headers=origin).status_code == 204
    for bad in (dict(event, ms=-1), dict(event, source="unknown"), dict(event, url="private")):
        assert client.post(metric, json=bad, headers=origin).status_code == 400
    assert client.post(metric, json=event, headers={"Origin": "https://other.invalid"}).status_code == 403
    from unittest.mock import patch
    track = {"artist": "Artist", "name": "Song"}
    art = "/api/music-art/" + server._cover_identity(track) + "?yandex=true"
    server.cached_api_set("listenbrainz_stale", 900, 200, {"track": track})
    with patch.object(server.requests, "get") as get, patch.object(server, "handle_http_telemetry") as telemetry:
        get.return_value.status_code = 451
        for _ in range(2):
            r_art = client.get(art)
            assert r_art.status_code == 204 and r_art.headers["X-Yandex-Art"] == "http-451"
        get.assert_called_once()
        telemetry.assert_not_called()
        assert client.get("/api/music-art/invalid?yandex=true").status_code == 404
        telemetry.assert_called_once()
    server._vod_traffic_recorder("vod_demo_1", 12345)
    server.flush_analytics_buffer()

    # 2. Логин в админку записывается в admin_audit_log
    r_login = client.post(
        "/api/admin",
        json={"login": "krafen", "password": "slice3-admin-pass"},
        headers={"Origin": "http://testserver"},
    )
    r_ov = client.get("/api/admin/overview?days=14")
    ov_json = r_ov.json()
    assert ov_json["kpis"]["period"]["artwork"] == {
        "shown": 1, "shown_catalog": 1, "load_ms": 123, "fallback": 1,
        "yandex_lookups": 1, "yandex_451": 1,
    }

    # 3. Очистка аналитики через /api/admin/cache/clear сохраняет audit_log
    r_clr = client.post(
        "/api/admin/cache/clear",
        json={"target": "analytics"},
        headers={"Origin": "http://testserver"},
    )
    r_ov2 = client.get("/api/admin/overview?days=14")
    ov2_json = r_ov2.json()
    assert ov2_json["kpis"]["period"]["artwork"] == {}

print(json.dumps({
    "watch_status": r_watch.status_code,
    "health_body": r_health.json(),
    "login_status": r_login.status_code,
    "ov_status": r_ov.status_code,
    "ov_ok": ov_json.get("ok"),
    "today_views": ov_json["kpis"]["today"]["views"],
    "today_bytes": ov_json["kpis"]["today"]["bytes_sent"],
    "geo_keys": sorted(ov_json["geo"].keys()),
    "audit_actions": [a["action"] for a in ov_json["audit_log"]],
    "clr_status": r_clr.status_code,
    "after_clr_views": ov2_json["kpis"]["today"]["views"],
    "after_clr_audit_actions": [a["action"] for a in ov2_json["audit_log"]],
}))
"""
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(out["watch_status"], 200)
            self.assertEqual(out["health_body"], {"ok": True})
            self.assertEqual(out["login_status"], 200)
            self.assertEqual(out["ov_status"], 200)
            self.assertTrue(out["ov_ok"])
            self.assertGreaterEqual(out["today_views"], 1)
            self.assertGreaterEqual(out["today_bytes"], 12345)
            self.assertIn("ipinfo_token_set", out["geo_keys"])
            self.assertIn("login", out["audit_actions"])
            self.assertEqual(out["clr_status"], 200)
            self.assertEqual(out["after_clr_views"], 0)
            self.assertIn("cache_clear", out["after_clr_audit_actions"])
            self.assertEqual(extract_response_bytes(SimpleNamespace(headers={"content-length": "256"})), 256)

    def test_boundaries_no_cycles_and_no_sql_outside_repositories(self) -> None:
        pkg_root = ROOT / "krafen_app"
        sql_stmt_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )

        for py_file in sorted(pkg_root.rglob("*.py")):
            rel = py_file.relative_to(ROOT).as_posix()
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source)
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)

            self.assertNotIn("server", imports, f"{rel} must not import server")

            if "/repositories/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("krafen_app.services"), f"{rel} must not import services ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel} must not import routes ({mod})")
            else:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                        self.fail(f"Direct DB execution call found outside repositories in {rel}: .{node.attr}()")
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        if sql_stmt_re.search(node.value):
                            self.fail(f"SQL literal found outside repositories in {rel}")

            if "/integrations/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel} must not import routes ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.services"), f"{rel} must not import services ({mod})")
                    self.assertNotIn("admin", mod.lower(), f"{rel} must not depend on admin ({mod})")

            if "/services/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("fastapi"), f"{rel} must not import fastapi ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel} must not import routes ({mod})")
                    self.assertNotIn("admin", mod.lower(), f"{rel} must not depend on admin ({mod})")

            mod_name = rel[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

        # За пределами repositories в server.py не должно остаться SQL к analytics.db
        srv_text = (ROOT / "server.py").read_text(encoding="utf-8")
        for tbl in ANALYTICS_DATA_TABLES + ("admin_audit_log",):
            self.assertNotIn(f"FROM {tbl}", srv_text, f"Raw analytics SQL remained in server.py for {tbl}")
            self.assertNotIn(f"INTO {tbl}", srv_text, f"Raw analytics SQL remained in server.py for {tbl}")


if __name__ == "__main__":
    unittest.main()
