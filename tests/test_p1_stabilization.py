"""Тесты стабилизационного этапа P1.4.1: единый KV, ApiCache, Suggestions/Import, Settings и полный JSON DR-цикл."""

from __future__ import annotations

import ast
import contextlib
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import LIST_SPECS, load_settings
from krafen_app.core.cache import ApiCache
from krafen_app.repositories.auth_repository import AuthRepository
from krafen_app.repositories.collections_repository import CollectionsRepository
from krafen_app.repositories.db import db_lock
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.suggestions_repository import SuggestionsRepository
from krafen_app.services.collections_service import NORMALIZERS, CollectionsService
from krafen_app.services.list_import_service import ListImportService
from krafen_app.services.suggestions_service import SuggestionsService


class P1StabilizationTests(unittest.TestCase):
    def test_kv_single_ownership_and_auth_repository_separation(self) -> None:
        auth_src = (ROOT / "krafen_app" / "repositories" / "auth_repository.py").read_text(encoding="utf-8")
        kv_src = (ROOT / "krafen_app" / "repositories" / "kv_repository.py").read_text(encoding="utf-8")

        # AuthRepository больше не владеет таблицей kv и не дублирует KVRepository
        self.assertNotIn("FROM kv", auth_src)
        self.assertNotIn("INTO kv", auth_src)
        for removed in ("kv_get", "kv_set", "read_tokens", "write_tokens", "read_vod_overrides", "write_vod_overrides"):
            self.assertNotIn(f"def {removed}", auth_src)
        self.assertIn("INTO kv", kv_src)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_db = tmp_path / "auth.db"
            (tmp_path / "tokens.json").write_text(json.dumps({"spotify_refresh_token": "tok_init"}), encoding="utf-8")

            kv_repo = KVRepository(auth_db, lock=db_lock)
            kv_repo.init_schema_and_migrate(tmp_path, now=1000)
            auth_repo = AuthRepository(auth_db, lock=db_lock)
            auth_repo.init_schema(now=1000)

            self.assertEqual(kv_repo.read_tokens(), {"spotify_refresh_token": "tok_init"})
            kv_repo.write_vod_overrides({"vod1": {"custom_title": "Кастом", "hidden": True}})
            self.assertEqual(kv_repo.read_vod_overrides()["vod1"]["custom_title"], "Кастом")

            secret = kv_repo.get_or_create_session_secret()
            self.assertEqual(kv_repo.get_or_create_session_secret(), secret)

            auth_repo.save_revoked_session("n1", expires_at=2000, now=1000)
            self.assertEqual(auth_repo.load_active_revoked_sessions(1000), {"n1": 2000})
            ok, chans = auth_repo.subscribe_push("https://fcm.googleapis.com/fcm/send/x", "p256", "auth", "krafen")
            self.assertTrue(ok)
            self.assertEqual(chans, ["krafen"])

            # Повторная инициализация не затирает существующие данные в auth.db
            kv_repo.init_schema_and_migrate(tmp_path, now=1100)
            auth_repo.init_schema(now=1100)
            self.assertEqual(kv_repo.get_or_create_session_secret(), secret)
            self.assertEqual(kv_repo.read_vod_overrides()["vod1"]["hidden"], True)
            self.assertEqual(auth_repo.count_push_subscriptions(), 1)

    def test_api_cache_ttl_invalidation_and_concurrency(self) -> None:
        now_box = [1000.0]
        cache = ApiCache(max_entries=4, now_fn=lambda: now_box[0])

        cache.set("k1", 10.0, 200, {"a": 1})
        cache.set("k2", 30.0, 200, {"b": 2})
        self.assertEqual(cache.count_active(), 2)
        self.assertEqual(cache.get("k1"), (200, {"a": 1}))

        now_box[0] = 1011.0
        self.assertIsNone(cache.get("k1"))
        self.assertEqual(cache.count_active(), 1)
        self.assertEqual(cache.get("k2"), (200, {"b": 2}))

        # Жёсткий лимит LRU действует и до истечения TTL.
        for idx in range(5):
            cache.set(f"extra_{idx}", 5.0, 200, {"idx": idx})
        self.assertEqual(cache.count_active(), 4)
        self.assertIsNone(cache.get("k2"))
        now_box[0] = 1020.0
        cache.set("fresh", 60.0, 200, {"fresh": True})
        self.assertEqual(cache.count_active(), 1)
        cache.set("k2", 30.0, 200, {})

        self.assertEqual(cache.invalidate("k2", "missing"), 1)
        self.assertIsNone(cache.get("k2"))
        self.assertEqual(cache.clear(), 1)
        self.assertEqual(cache.count_active(), 0)

        # Конкурентная работа
        conc_cache = ApiCache(max_entries=512)
        errors: list[BaseException] = []

        def _worker(tid: int) -> None:
            try:
                for j in range(40):
                    key = f"w_{tid}_{j % 10}"
                    conc_cache.set(key, 60.0, 200, {"t": tid, "j": j})
                    conc_cache.get(key)
                    if j % 15 == 0:
                        conc_cache.invalidate(key)
                    conc_cache.count_active()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_import_limits_formats_and_conflict(self):
        collections, search = mock.Mock(), mock.Mock()
        service = ListImportService(collections_service=collections, media_search=search)
        collections.read_list.return_value = {"items": [], "revision": 1}
        collections.update_list_atomic.return_value = (False, {"revision": 2})
        def run(raw):
            return service.import_list({"target": "watchlist", "raw": raw}, owner="krafen")

        csv_header = "title,type,status,rating,year\n"
        for raw in ("A\n" * 251, csv_header + "A,movie,watched,1,1990\n" * 251,
                    json.dumps([{"title": "A"}] * 251),
                    "<xml>" + "<anime><series_title>A</series_title></anime>" * 251 + "</xml>"):
            self.assertEqual(run(raw)[1]["error"], "import_limit")
        collections.read_list.assert_not_called()
        for failure in (None, TimeoutError()):
            search.find_first.reset_mock()
            search.find_first.side_effect = failure
            search.find_first.return_value = None
            self.assertEqual(run("\n".join(f"Title {i}" for i in range(250))),
                             (409, {"error": "revision_conflict", "revision": 2}, ""))
            self.assertEqual(search.find_first.call_count, 15)

        search.find_first.reset_mock()
        with mock.patch("krafen_app.services.list_import_service.SEARCH_BUDGET", 0):
            self.assertEqual(run("Movie")[0], 409)
            search.find_first.assert_not_called()
        collections.update_list_atomic.side_effect = lambda name, rev, items, **kw: (True, {"items": items})
        csv_data = csv_header + "Dune,movie,watched,9,1984\nDune,movie,planned,0,2021"
        self.assertEqual(run(csv_data)[1]["added"], 2)
        collections.read_list.return_value["items"] = collections.update_list_atomic.call_args.args[2]
        self.assertEqual(run(csv_data)[1]["skipped"], 2)

    def test_suggestion_rollback_and_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "krafen.db"
            repo = CollectionsRepository(db)
            repo.init_schema_and_seed(data_dir=root, seed_sql_path=root / "seed.sql", normalizers=NORMALIZERS)
            service = CollectionsService(repo)
            suggestions = SuggestionsRepository(db)
            mod = SuggestionsService(suggestions, collections_service=service)
            mod.create_public_suggestion({"kind": "game", "title": "Hades", "ext_id": "igdb_123"})
            sid = mod.list_pending()[0]["id"]
            def accept():
                return mod.resolve_suggestion({"id": sid, "action": "accept"}, owner="danonsha")[0]
            self.assertFalse(service.read_list("gamelist", owner="danonsha")["items"])
            with mock.patch.dict(LIST_SPECS["gamelist"], max_items=0):
                self.assertEqual(accept(), 422)
            with contextlib.closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TRIGGER reject_status BEFORE UPDATE ON suggestions BEGIN SELECT RAISE(ABORT,'test'); END")
                with self.assertRaises(sqlite3.IntegrityError):
                    accept()
                conn.execute("DROP TRIGGER reject_status")
            self.assertEqual(suggestions.get_by_id(sid)["status"], "pending")
            self.assertEqual(repo.get_state("gamelist", "danonsha")["revision"], 0)
            self.assertEqual(accept(), 200)
            self.assertEqual(accept(), 409)
            self.assertEqual(len(service.read_list("gamelist", owner="danonsha")["items"]), 1)
            self.assertEqual(repo.get_state("gamelist", "krafen")["items"], [])

    def test_suggestions_service_and_list_import_service_with_ports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "krafen.db"
            col_repo = CollectionsRepository(db_path, lock=db_lock)
            col_repo.init_schema_and_seed(
                data_dir=data_dir,
                seed_sql_path=data_dir / "missing.sql",
                gdrive_folder_id="",
                normalizers=NORMALIZERS,
            )
            col_svc = CollectionsService(col_repo, list_specs=LIST_SPECS)
            sug_repo = SuggestionsRepository(db_path, lock=db_lock)
            alerts: list[tuple[str, str]] = []
            sug_svc = SuggestionsService(
                sug_repo,
                collections_service=col_svc,
                maybe_send_tg_alert_fn=lambda k, m, **kw: alerts.append((k, m)) or True,
            )

            st_bad, body_bad = sug_svc.create_public_suggestion({"kind": "bad", "title": "Abc"})
            self.assertEqual(st_bad, 400)
            self.assertEqual(body_bad["error"], "invalid_kind")

            st_ok, _ = sug_svc.create_public_suggestion(
                {"kind": "movie", "title": "Your Name", "media_type": "anime", "year": "2016", "author": "fan"}
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(len(alerts), 1)
            pending = sug_svc.list_pending()
            self.assertEqual(len(pending), 1)

            r_st, r_body, _ = sug_svc.resolve_suggestion({"id": pending[0]["id"], "action": "accept"}, owner="krafen")
            self.assertEqual(r_st, 200)
            self.assertTrue(r_body["ok"])
            self.assertEqual(col_svc.read_list("watchlist")["items"][0]["title"], "Your Name")

            class _FakeSearchPort:
                def __init__(self) -> None:
                    self.queries: list[tuple[str, str, str]] = []

                def find_first(self, *, target: str, media_type: str, query: str) -> dict[str, Any] | None:
                    self.queries.append((target, media_type, query))
                    return {
                        "id": f"ext_{query}",
                        "poster": "https://example.com/p.jpg",
                        "year": "2020",
                        "titleRu": "Русское название",
                    }

            search_port = _FakeSearchPort()
            imp_svc = ListImportService(collections_service=col_svc, media_search=search_port)
            i_st, i_body, _ = imp_svc.import_list(
                {"target": "watchlist", "raw": "Your Name\nInception", "enrich": True},
                owner="krafen",
            )
            self.assertEqual(i_st, 200)
            self.assertEqual(i_body["added"], 1)  # Your Name пропущен как дубликат
            self.assertEqual(i_body["skipped"], 1)
            self.assertEqual(i_body["enriched"], 1)
            self.assertEqual(search_port.queries, [("watchlist", "movie", "Inception")])
            titles = [it["title"] for it in col_svc.read_list("watchlist")["items"]]
            self.assertEqual(titles, ["Inception", "Your Name"])

    def test_settings_recorder_flags_and_full_json_backup_restore_cycle_with_vod_overrides(self) -> None:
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
            env["ADMIN_PASSWORD"] = "stab-pass"
            env["VOD_ENABLED"] = "1"
            env["RECORDER"] = "1"
            env["RECORDER_CHANNEL"] = "test_rec_chan"

            # Проверка чтения RECORDER и RECORDER_CHANNEL из Settings без os.environ в AdminService
            settings = None
            with unittest.mock.patch.dict(os.environ, env, clear=False):
                settings = load_settings(ROOT, Path(tmp) / ".env")
            self.assertTrue(settings.recorder_enabled)
            self.assertEqual(settings.recorder_channel, "test_rec_chan")

            script = """
import json
from fastapi.testclient import TestClient
import server

with TestClient(server.app) as client:
    # Проверка прокси-функций и общего _api_cache
    server.kv_set("probe_key", {"x": 7})
    assert server.kv_get("probe_key") == {"x": 7}
    assert server._kv_repo.get("probe_key") == {"x": 7}

    server.cached_api_set("probe_api", 60.0, 200, {"hello": "world"})
    assert server.cached_api_get("probe_api") == (200, {"hello": "world"})
    assert server._api_cache.count_active() >= 1

    # Вход и настройка коллекций + vod_overrides
    assert client.post("/api/admin", json={"login": "krafen", "password": "stab-pass"}, headers={"Origin": "http://testserver"}).status_code == 200
    assert client.put(
        "/api/watchlist",
        json={"revision": 0, "items": [{"id": "w_dr", "title": "Backup Movie", "type": "movie", "status": "watched", "rating": 9}]},
        headers={"Origin": "http://testserver"},
    ).status_code == 200
    assert client.post(
        "/api/admin/vods/override",
        json={"vod_id": "2026-01-01_10-00", "custom_title": "Редкий стрим", "custom_note": "заметка", "hidden": True},
        headers={"Origin": "http://testserver"},
    ).status_code == 200

    # 1. Экспорт JSON /api/admin/backup должен содержать collections И vod_overrides
    b_resp = client.get("/api/admin/backup")
    backup_payload = b_resp.json()
    assert "vod_overrides" in backup_payload
    assert backup_payload["vod_overrides"]["2026-01-01_10-00"]["custom_title"] == "Редкий стрим"

    # 2. Затираем состояние (очищаем watchlist и сбрасываем vod_override)
    wl_cur = client.get("/api/watchlist").json()
    assert client.put("/api/watchlist", json={"revision": wl_cur["revision"], "items": []}, headers={"Origin": "http://testserver"}).status_code == 200
    assert client.post("/api/admin/vods/override", json={"vod_id": "2026-01-01_10-00", "reset": True}, headers={"Origin": "http://testserver"}).status_code == 200
    assert server.read_vod_overrides() == {}
    assert client.get("/api/watchlist").json()["items"] == []

    # 3. Полное восстановление POST /api/admin/restore возвращает и коллекции, и vod_overrides
    r_resp = client.post("/api/admin/restore", json=backup_payload, headers={"Origin": "http://testserver"})
    wl_restored = client.get("/api/watchlist").json()
    ov = client.get("/api/admin/overview?days=14").json()

    # 4. Очистка API-кэша сбрасывает ApiCache
    assert client.post("/api/admin/cache/clear", json={"target": "api"}, headers={"Origin": "http://testserver"}).status_code == 200
    cache_after_clear = server._api_cache.count_active()

print(json.dumps({
    "backup_status": b_resp.status_code,
    "restore_status": r_resp.status_code,
    "wl_restored_titles": [x["title"] for x in wl_restored["items"]],
    "restored_overrides": server.read_vod_overrides(),
    "rec_detail": next(i["detail"] for i in ov["integrations"] if i["id"] == "recorder"),
    "cache_after_clear": cache_after_clear,
    "parse_import_compat": len(server._parse_import_rows("watchlist", "Movie A")),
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
            self.assertEqual(out["backup_status"], 200)
            self.assertEqual(out["restore_status"], 200)
            self.assertEqual(out["wl_restored_titles"], ["Backup Movie"])
            self.assertEqual(out["restored_overrides"]["2026-01-01_10-00"]["custom_title"], "Редкий стрим")
            self.assertTrue(out["restored_overrides"]["2026-01-01_10-00"]["hidden"])
            self.assertEqual(out["cache_after_clear"], 0)
            self.assertEqual(out["parse_import_compat"], 1)

    def test_stabilization_boundaries_no_unused_imports_and_no_env_leaks_in_domain(self) -> None:
        # 1. AdminService и остальные доменные сервисы не читают os.environ напрямую
        for svc_file in sorted((ROOT / "krafen_app" / "services").glob("*.py")):
            src = svc_file.read_text(encoding="utf-8")
            self.assertNotIn("os.environ", src, f"{svc_file.name} must read config from Settings, not os.environ")

        # 2. В server.py и всех модулях krafen_app нет неиспользуемых импортов и циклов
        for root_p in list(sorted((ROOT / "krafen_app").rglob("*.py"))) + [ROOT / "server.py"]:
            rel = root_p.relative_to(ROOT).as_posix()
            tree = ast.parse(root_p.read_text(encoding="utf-8"))
            imported: dict[str, int] = {}
            used: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        asname = a.asname or a.name.split(".")[0]
                        if not asname.startswith("__"):
                            imported[asname] = node.lineno
                elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                    for a in node.names:
                        imported[a.asname or a.name] = node.lineno
                elif isinstance(node, ast.Name):
                    used.add(node.id)
            unused = {name: ln for name, ln in imported.items() if name not in used}
            self.assertEqual(unused, {}, f"Unused imports found in {rel}: {unused}")

            if rel.startswith("krafen_app/"):
                mod_name = rel[:-3].replace("/", ".")
                if mod_name.endswith(".__init__"):
                    mod_name = mod_name[: -len(".__init__")]
                importlib.import_module(mod_name)


if __name__ == "__main__":
    unittest.main()
