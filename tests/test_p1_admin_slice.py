"""Тесты P1 / Среза 4: AdminService, Admin Routes, Suggestions, Backup ZIP/JSON, Wrapped и общий кэш."""

from __future__ import annotations

import ast
import contextlib
import importlib
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import DEFAULT_PROFILE, LIST_SPECS
from krafen_app.repositories.collections_repository import CollectionsRepository
from krafen_app.repositories.db import db_lock
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.suggestions_repository import SuggestionsRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.backup_service import BackupService, BackupValidationError
from krafen_app.services.collections_service import NORMALIZERS, CollectionsService
from krafen_app.services.wrapped_service import CompositeWrappedSourceProvider, WrappedService


class P1AdminSliceTests(unittest.TestCase):
    def _init_temp_krafen_db(self, db_path: Path, data_dir: Path) -> CollectionsRepository:
        repo = CollectionsRepository(db_path, lock=db_lock)
        repo.init_schema_and_seed(
            data_dir=data_dir,
            seed_sql_path=data_dir / "missing_seed.sql",
            gdrive_folder_id="",
            normalizers=NORMALIZERS,
        )
        VodRepository(db_path, lock=db_lock).init_schema_and_seed(gdrive_folder_id="")
        return repo

    def test_suggestions_repository_crud_and_data_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "krafen.db"
            col_repo = self._init_temp_krafen_db(db_path, data_dir)
            sug_repo = SuggestionsRepository(db_path, lock=db_lock)

            sid1 = sug_repo.create(
                kind="movie",
                ext_id="tmdb_1",
                title="Spirited Away",
                title_ru="Унесённые призраками",
                year="2001",
                media_type="anime",
                image="https://example.com/a.jpg",
                note="классика",
                author="зритель",
                link="https://example.com/watch",
                created_at=100,
            )
            sid2 = sug_repo.create(
                kind="game",
                ext_id="igdb_2",
                title="Hades",
                title_ru="",
                year="2020",
                media_type="game",
                image="",
                note="",
                author="аноним",
                link="",
                created_at=200,
            )
            self.assertGreater(sid1, 0)
            self.assertGreater(sid2, sid1)

            pending = sug_repo.list_pending()
            self.assertEqual([r["id"] for r in pending], [sid2, sid1])
            self.assertIs(type(pending[0]), dict)

            resolved = sug_repo.resolve(sid1, "accepted")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["status"], "accepted")
            self.assertEqual([r["id"] for r in sug_repo.list_pending()], [sid2])

            # Повторная инициализация схемы сохраняет существующие предложения
            col_repo.init_schema_and_seed(
                data_dir=data_dir,
                seed_sql_path=data_dir / "missing_seed.sql",
                gdrive_folder_id="",
                normalizers=NORMALIZERS,
            )
            all_sugs = sug_repo.list_all()
            self.assertEqual(len(all_sugs), 2)
            self.assertEqual(sug_repo.get_by_id(sid1)["status"], "accepted")
            self.assertEqual(sug_repo.get_by_id(sid2)["status"], "pending")

    def test_wrapped_empty_and_populated_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "krafen.db"
            col_repo = self._init_temp_krafen_db(db_path, data_dir)
            col_svc = CollectionsService(col_repo, list_specs=LIST_SPECS)
            vod_repo = VodRepository(db_path, lock=db_lock)
            wrapped = WrappedService(CompositeWrappedSourceProvider(col_svc, vod_repo))

            empty_res = wrapped.get_wrapped_stats(owner="krafen", target_year="")
            self.assertEqual(empty_res["available_years"], ["all"])
            self.assertEqual(empty_res["selected_year"], "all")
            self.assertEqual(empty_res["summary"]["total_watched"], 0)
            self.assertEqual(empty_res["summary"]["games_total"], 0)
            self.assertEqual(empty_res["summary"]["vods_count"], 0)

            col_svc.save_raw_list(
                "watchlist",
                0,
                [
                    {
                        "id": "w1",
                        "title": "Dune",
                        "type": "movie",
                        "status": "watched",
                        "rating": 9,
                        "poster": "https://example.com/dune.jpg",
                        "favorite": True,
                        "year": "2021",
                        "addedAt": 1700000000000,  # 2023
                    },
                    {
                        "id": "w2",
                        "title": "Frieren",
                        "type": "anime",
                        "status": "watched",
                        "rating": 10,
                        "poster": "https://example.com/frieren.jpg",
                        "year": "2023",
                        "addedAt": 1740000000000,  # 2025
                    },
                ],
                owner="krafen",
            )
            col_svc.save_raw_list(
                "gamelist",
                0,
                [
                    {
                        "id": "g1",
                        "title": "Hollow Knight",
                        "status": "completed",
                        "rating": 9.5,
                        "cover": "https://example.com/hk.jpg",
                        "genres": ["Metroidvania"],
                        "platforms": ["PC"],
                        "year": "2017",
                        "addedAt": 1700000000000,  # 2023
                    }
                ],
                owner="krafen",
            )
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO drive_vods (id, drive_id, title, sort_key, duration_s, started_at) VALUES (?, ?, ?, ?, ?, ?)",
                    ("vod1", "drv1", "Stream 1", "2025-01-01", 7200, "2025-02-10T18:00:00Z"),
                )
                conn.commit()

            all_res = wrapped.get_wrapped_stats(owner="krafen", target_year="all")
            self.assertEqual(all_res["selected_year"], "all")
            self.assertIn("2025", all_res["available_years"])
            self.assertIn("2023", all_res["available_years"])
            self.assertEqual(all_res["summary"]["total_watched"], 2)
            self.assertEqual(all_res["summary"]["movies_count"], 1)
            self.assertEqual(all_res["summary"]["anime_count"], 1)
            self.assertEqual(all_res["summary"]["games_completed"], 1)
            self.assertEqual(all_res["summary"]["total_vod_hours"], 2.0)
            self.assertEqual(all_res["top_platforms"][0]["name"], "PC")
            self.assertEqual(all_res["top_genres"][0]["name"], "Metroidvania")

            y2023 = wrapped.get_wrapped_stats(owner="krafen", target_year="2023")
            self.assertEqual(y2023["selected_year"], "2023")
            self.assertEqual(y2023["summary"]["total_watched"], 1)
            self.assertEqual(y2023["summary"]["vods_count"], 0)

    def test_backup_zip_security_validation_and_error_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp) / "site"
            data_dir = root_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            img_cache = data_dir / "img_cache"
            img_cache.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "krafen.db"
            auth_db = data_dir / "auth.db"
            analytics_db = data_dir / "analytics.db"
            with contextlib.closing(sqlite3.connect(analytics_db)) as analytics:
                analytics.execute("CREATE TABLE sample (n INTEGER)")

            # Создаём тестовые файлы проекта, секрет .env и кэши
            (root_dir / "index.html").write_text("<html>orig</html>", encoding="utf-8")
            (root_dir / "krafen_app").mkdir(parents=True, exist_ok=True)
            (root_dir / "krafen_app" / "__init__.py").write_text("", encoding="utf-8")
            (root_dir / "krafen_app" / "config.py").write_text("X = 1\n", encoding="utf-8")
            (root_dir / ".env").write_text("ADMIN_PASSWORD=topsecret\n", encoding="utf-8")
            (root_dir / ".cache").mkdir(exist_ok=True)
            (root_dir / ".cache" / "tmp.txt").write_text("cache", encoding="utf-8")
            (root_dir / ".local").mkdir(exist_ok=True)
            (root_dir / ".local" / "state.txt").write_text("local", encoding="utf-8")
            auth_db.write_bytes(b"auth-secret-bytes")

            col_repo = self._init_temp_krafen_db(db_path, data_dir)
            col_svc = CollectionsService(col_repo, list_specs=LIST_SPECS)
            kv_repo = KVRepository(auth_db, lock=db_lock)
            backup_svc = BackupService(
                root_dir=root_dir,
                db_path_provider=db_path,
                analytics_db_path_provider=analytics_db,
                img_cache_dir_provider=img_cache,
                collections_service=col_svc,
                kv_repo=kv_repo,
            )

            col_svc.save_raw_list(
                "watchlist",
                0,
                [{"id": "w1", "title": "Original Title", "type": "movie", "status": "watched"}],
                owner="krafen",
            )

            col_svc.save_raw_list(
                "watchlist", 0,
                [{"id": "second", "title": "Second", "type": "series", "status": "planned"}],
                owner="danonsha",
            )
            raw_zip = backup_svc.build_full_server_backup_zip()
            restored_root = Path(tmp) / "restored"
            backup_svc.restore_from_zip(raw_zip, target_root=restored_root)
            restored_repo = CollectionsRepository(restored_root / "data/krafen.db")
            for profile in ("krafen", "danonsha"):
                for name in LIST_SPECS:
                    self.assertEqual(restored_repo.get_state(name, profile), col_repo.get_state(name, profile))
            for db in ("krafen.db", "analytics.db"):
                with contextlib.closing(sqlite3.connect(restored_root / "data" / db)) as conn:
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))

            entries = backup_svc.validate_backup_zip(raw_zip)
            self.assertIn("krafen_app/config.py", entries)
            self.assertIn("data/krafen.db", entries)
            self.assertNotIn(".env", entries)
            self.assertNotIn("data/auth.db", entries)
            self.assertFalse(any(e.startswith((".cache/", ".local/")) for e in entries))

            # 1. Zip Slip & запрещённые пути отклоняются до записи на диск
            for bad_name in ("../evil.txt", "data/../../evil.txt", "/etc/passwd", ".env", "data/auth.db", "a\\b.txt"):
                bad_buf = io.BytesIO()
                with zipfile.ZipFile(bad_buf, "w") as zf:
                    zf.writestr(bad_name, "bad")
                with self.assertRaises(BackupValidationError):
                    backup_svc.validate_backup_zip(bad_buf.getvalue())

            # 2. Симлинки в ZIP отклоняются
            sym_buf = io.BytesIO()
            with zipfile.ZipFile(sym_buf, "w") as zf:
                zi = zipfile.ZipInfo("krafen_app/link.py")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "/etc/passwd")
            with self.assertRaises(BackupValidationError):
                backup_svc.validate_backup_zip(sym_buf.getvalue())

            # 3. Невалидный data/krafen.db внутри архива отклоняется ДО перезаписи существующей БД
            bad_db_buf = io.BytesIO()
            with zipfile.ZipFile(bad_db_buf, "w") as zf:
                zf.writestr("index.html", "<html>corrupted-should-not-apply</html>")
                zf.writestr("data/krafen.db", "not-a-sqlite-file")
            with self.assertRaises(BackupValidationError):
                backup_svc.restore_from_zip(bad_db_buf.getvalue(), target_root=root_dir, allowed_prefixes=("index.html", "data/"))
            self.assertEqual((root_dir / "index.html").read_text(encoding="utf-8"), "<html>orig</html>")
            self.assertEqual(col_svc.read_list("watchlist", use_cache=False)["items"][0]["title"], "Original Title")

            # 4. Корректное восстановление из валидного архива
            (root_dir / "index.html").write_text("<html>stale</html>", encoding="utf-8")
            restored = backup_svc.restore_from_zip(raw_zip, target_root=root_dir, allowed_prefixes=("index.html",))
            self.assertEqual(restored, ["index.html"])
            self.assertEqual((root_dir / "index.html").read_text(encoding="utf-8"), "<html>orig</html>")

            # 5. JSON backup restore не повреждает БД при ошибке нормализации (invalid_items)
            status_bad, body_bad, _ = backup_svc.import_collections_backup(
                {"collections": {"watchlist": {"items": [{"bad": "item"}]}}},
                DEFAULT_PROFILE,
            )
            self.assertEqual(status_bad, 400)
            self.assertEqual(body_bad["error"], "invalid_items")
            self.assertEqual(col_svc.read_list("watchlist")["items"][0]["title"], "Original Title")

            # 6. Совместимость со старым форматом бэкапа (list вместо {items, revision})
            status_ok, body_ok, _ = backup_svc.import_collections_backup(
                {"collections": {"watchlist": [{"id": "old1", "title": "Legacy Item", "type": "movie", "status": "planned"}]}},
                DEFAULT_PROFILE,
            )
            self.assertEqual(status_ok, 200)
            self.assertEqual(body_ok["restored"]["watchlist"], 1)
            self.assertEqual(col_svc.read_list("watchlist")["items"][0]["title"], "Legacy Item")

    def test_admin_http_routes_roles_csrf_ratelimit_cache_and_backup_via_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["VOD_ENABLED"] = "1"
            env["DATA_DIR"] = str(Path(tmp) / "data")
            env["RECORD_DIR"] = str(Path(tmp) / "vods")
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["TWITCH_PUSH_POLL"] = "0"
            env["GDRIVE_FOLDER_ID"] = ""
            env["IPINFO_TOKEN"] = ""
            env["TELEGRAM_BOT_TOKEN"] = ""
            env["ADMIN_PASSWORD"] = "admin-slice4-pass"
            env["ADMIN_PASSWORD_DANONSHA"] = "danonsha-slice4-pass"

            script = """
import io, json, zipfile
from fastapi.testclient import TestClient
import server

with TestClient(server.app) as client:
    # Проверка единого владельца кэша: _list_cache -> _collections_service._cache
    assert server._list_cache is server._collections_service._cache
    assert server._list_cache_lock is server._collections_service._cache_lock

    h = client.get("/api/health")
    wl0 = client.get("/api/watchlist")
    w_empty = client.get("/api/wrapped")

    # Неавторизованный доступ запрещён
    ov_unauth = client.get("/api/admin/overview")
    zip_unauth = client.get("/api/admin/backup/zip")

    # CSRF блокирует запрос без Origin
    sug_csrf = client.post("/api/suggestions", json={"kind": "movie", "title": "Matrix"})

    # Вход под ролью danonsha: её сессия работает на /api/admin с X-Krafen-Profile: danonsha, но НЕ пускает на /api/admin/overview (DEFAULT_PROFILE)
    r_login_dan = client.post(
        "/api/admin",
        json={"login": "danonsha", "password": "danonsha-slice4-pass"},
        headers={"Origin": "http://testserver"},
    )
    dan_check = client.get("/api/admin", headers={"X-Krafen-Profile": "danonsha"})
    dan_ov_denied = client.get("/api/admin/overview", headers={"X-Krafen-Profile": "danonsha"})

    # Публичная предложка (до входа или с новой сессией)
    sug_ok = client.post(
        "/api/suggestions",
        json={"kind": "movie", "title": "Interstellar", "media_type": "movie", "year": "2014", "author": "tester"},
        headers={"Origin": "http://testserver"},
    )

    # Логин krafen
    r_login = client.post(
        "/api/admin",
        json={"login": "krafen", "password": "admin-slice4-pass"},
        headers={"Origin": "http://testserver"},
    )
    r_ov = client.get("/api/admin/overview?days=14")
    ov = r_ov.json()
    pending_id = ov["suggestions"][0]["id"]

    # Accept suggestion -> добавляется в watchlist и обновляет общий кэш CollectionsService
    r_res = client.post(
        "/api/admin/suggestions/resolve",
        json={"id": pending_id, "action": "accept"},
        headers={"Origin": "http://testserver"},
    )
    wl1 = client.get("/api/watchlist")
    wrapped_after = client.get("/api/wrapped").json()

    # Читаем секции AdminService напрямую для проверки согласованности
    svc_ov = server._admin_service.get_overview(owner="krafen", span_days=14, server_started_at=server._SERVER_STARTED_AT)

    # JSON backup export & legacy/new restore + error resilience
    b_json_resp = client.get("/api/admin/backup")
    b_json = b_json_resp.json()
    bad_restore = client.post(
        "/api/admin/restore",
        json={"collections": {"watchlist": {"items": [{"broken": True}]}}},
        headers={"Origin": "http://testserver"},
    )
    good_restore = client.post(
        "/api/admin/restore",
        json=b_json,
        headers={"Origin": "http://testserver"},
    )

    # Server ZIP backup -> проверяем krafen_app/, отсутствие секретов
    zip_resp = client.get("/api/admin/backup/zip")
    with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
        zip_names = zf.namelist()

    # Cache clear сбрасывает единый кэш CollectionsService
    cache_before = server._collections_service.cache_entry_count()
    r_clr = client.post(
        "/api/admin/cache/clear",
        json={"target": "api"},
        headers={"Origin": "http://testserver"},
    )
    cache_after = server._collections_service.cache_entry_count()

    # Rate limit на /api/suggestions (лимит 5/600s; 1-й был sug_ok, делаем ещё 5 -> 6-й даёт 429)
    rl_statuses = [
        client.post(
            "/api/suggestions",
            json={"kind": "other", "title": f"Sug {idx}"},
            headers={"Origin": "http://testserver"},
        ).status_code
        for idx in range(5)
    ]

print(json.dumps({
    "health": h.json(),
    "wl0": wl0.status_code,
    "w_empty_total": w_empty.json()["summary"]["total_watched"],
    "ov_unauth": ov_unauth.status_code,
    "zip_unauth": zip_unauth.status_code,
    "sug_csrf": sug_csrf.status_code,
    "dan_login": r_login_dan.status_code,
    "dan_ok": dan_check.json()["ok"],
    "dan_ov_denied": dan_ov_denied.status_code,
    "sug_ok": sug_ok.status_code,
    "krafen_login": r_login.status_code,
    "ov_status": r_ov.status_code,
    "ov_keys": sorted(ov.keys()),
    "svc_ov_keys": sorted(svc_ov.keys()),
    "r_res": r_res.status_code,
    "wl1_titles": [i["title"] for i in wl1.json()["items"]],
    "wrapped_total_after": wrapped_after["summary"]["total_watched"],
    "b_schema": b_json.get("schema"),
    "bad_restore": bad_restore.status_code,
    "good_restore": good_restore.status_code,
    "zip_status": zip_resp.status_code,
    "zip_has_krafen_app": any(n.startswith("krafen_app/") for n in zip_names),
    "zip_has_admin_route": "krafen_app/routes/admin.py" in zip_names,
    "zip_has_env": ".env" in zip_names,
    "zip_has_auth_db": "data/auth.db" in zip_names,
    "cache_before": cache_before,
    "r_clr": r_clr.status_code,
    "cache_after": cache_after,
    "rl_statuses": rl_statuses,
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
            self.assertEqual(out["health"], {"ok": True})
            self.assertEqual(out["wl0"], 200)
            self.assertEqual(out["w_empty_total"], 0)
            self.assertEqual(out["ov_unauth"], 401)
            self.assertEqual(out["zip_unauth"], 401)
            self.assertEqual(out["sug_csrf"], 403)
            self.assertEqual(out["dan_login"], 200)
            self.assertTrue(out["dan_ok"])
            self.assertEqual(out["dan_ov_denied"], 401)
            self.assertEqual(out["sug_ok"], 200)
            self.assertEqual(out["krafen_login"], 200)
            self.assertEqual(out["ov_status"], 200)
            expected_ov_keys = sorted(
                [
                    "ok",
                    "span_days",
                    "realtime",
                    "kpis",
                    "charts",
                    "breakdowns",
                    "collections",
                    "vods",
                    "caches",
                    "geo",
                    "system",
                    "integrations",
                    "backup",
                    "suggestions",
                    "audit_log",
                ]
            )
            self.assertEqual(out["ov_keys"], expected_ov_keys)
            self.assertEqual(out["svc_ov_keys"], expected_ov_keys)
            self.assertEqual(out["r_res"], 200)
            self.assertIn("Interstellar", out["wl1_titles"])
            self.assertEqual(out["wrapped_total_after"], 1)
            self.assertEqual(out["b_schema"], "krafen-backup-v1")
            self.assertEqual(out["bad_restore"], 400)
            self.assertEqual(out["good_restore"], 200)
            self.assertEqual(out["zip_status"], 200)
            self.assertTrue(out["zip_has_krafen_app"])
            self.assertTrue(out["zip_has_admin_route"])
            self.assertFalse(out["zip_has_env"])
            self.assertFalse(out["zip_has_auth_db"])
            self.assertGreater(out["cache_before"], 0)
            self.assertEqual(out["r_clr"], 200)
            self.assertEqual(out["cache_after"], 0)
            self.assertEqual(out["rl_statuses"][-1], 429)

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
            if "/repositories/" not in rel:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                        self.fail(f"DB execution call outside repositories in {rel}: .{node.attr}()")
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_stmt_re.search(node.value):
                        self.fail(f"SQL literal outside repositories in {rel}")

            if "/services/" in rel or "/repositories/" in rel or "/integrations/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("fastapi"), f"{rel} must not import fastapi ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel} must not import routes ({mod})")

            if "/repositories/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("krafen_app.services"), f"{rel} must not import services ({mod})")

            mod_name = rel[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

        # В server.py больше не должно остаться прямого SQL к suggestions или collection_meta
        srv_text = (ROOT / "server.py").read_text(encoding="utf-8")
        for tbl in ("suggestions", "collection_meta", "watchlist_items", "gamelist_items", "setup_items", "wishlist_items"):
            self.assertNotIn(f"FROM {tbl}", srv_text, f"Raw collection/suggestion SQL remained in server.py: {tbl}")
            self.assertNotIn(f"INTO {tbl}", srv_text, f"Raw collection/suggestion SQL remained in server.py: {tbl}")


if __name__ == "__main__":
    unittest.main()
