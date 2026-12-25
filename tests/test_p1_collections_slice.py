"""Тесты первого вертикального среза P1: repositories, CollectionsService, роутер и архитектурные инварианты."""

from __future__ import annotations

import ast
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from krafen_app.config import LIST_SPECS
from krafen_app.repositories.collections_repository import CollectionsRepository
from krafen_app.repositories.db import sqlite_connect
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.services.collections_service import CollectionsService, InvalidCollection, NORMALIZERS
from krafen_app.services.list_import_service import ListImportService

ROOT = Path(__file__).resolve().parent.parent


class P1CollectionsSliceTests(unittest.TestCase):
    def test_kv_repository_roundtrip_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_db = Path(tmp) / "auth.db"
            with sqlite_connect(auth_db, restrict_permissions=True) as conn:
                conn.execute(
                    "CREATE TABLE kv (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at INTEGER NOT NULL)"
                )

            repo = KVRepository(auth_db)
            self.assertEqual(repo.get("missing", {"a": 1}), {"a": 1})
            repo.set("sample", {"nested": [1, "x"]})
            self.assertEqual(repo.get("sample"), {"nested": [1, "x"]})

            repo.write_tokens({"spotify_refresh_token": "tok123"})
            self.assertEqual(repo.read_tokens(), {"spotify_refresh_token": "tok123"})

            repo.write_vod_overrides({"v1": {"custom_title": "Stream", "hidden": False}})
            self.assertEqual(repo.read_vod_overrides(), {"v1": {"custom_title": "Stream", "hidden": False}})

    def test_collections_repository_atomic_revision_and_owner_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "krafen.db"
            repo = CollectionsRepository(db_path)
            repo.init_schema_and_seed(
                data_dir=tmp_path,
                seed_sql_path=tmp_path / "seed.sql",
                gdrive_folder_id="",
                normalizers=NORMALIZERS,
            )

            init_k = repo.get_state("watchlist", owner="krafen")
            init_d = repo.get_state("watchlist", owner="danonsha")
            self.assertEqual(init_k, {"revision": 0, "items": []})
            self.assertEqual(init_d, {"revision": 0, "items": []})

            sample_item = {
                "id": "m1",
                "title": "Dune",
                "titleRu": "Дюна",
                "year": "2021",
                "type": "movie",
                "status": "watched",
                "poster": "https://image.tmdb.org/t/p/w342/a.jpg",
                "rating": 9,
                "review": "Great",
                "tags": ["sci-fi"],
                "favorite": True,
                "addedAt": 1000,
                "updatedAt": 2000,
            }
            ok, state1 = repo.update_atomic("watchlist", 0, [sample_item], owner="krafen")
            self.assertTrue(ok)
            self.assertEqual(state1["revision"], 1)
            self.assertEqual(len(state1["items"]), 1)
            self.assertNotIsInstance(state1["items"][0], sqlite3.Row)

            # Профиль danonsha остаётся полностью изолированным.
            self.assertEqual(repo.get_state("watchlist", owner="danonsha"), {"revision": 0, "items": []})

            # Конфликт ревизий: ожидание устаревшей rev=0 не перезаписывает данные.
            ok_conflict, conflict_state = repo.update_atomic("watchlist", 0, [], owner="krafen")
            self.assertFalse(ok_conflict)
            self.assertEqual(conflict_state["revision"], 1)
            self.assertEqual(len(conflict_state["items"]), 1)

    def test_reject_lossy_saves_and_mixed_restore_before_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = CollectionsRepository(root / "test.db")
            repo.init_schema_and_seed(data_dir=root, seed_sql_path=root / "seed.sql", normalizers=NORMALIZERS)
            svc = CollectionsService(repo)
            for owner in ("krafen", "danonsha"):
                for name, fields in {
                    "watchlist": dict(type="movie", status="planned"),
                    "gamelist": dict(status="playing"),
                    "setup": dict(group="pc", category="cpu"),
                    "wishlist": dict(category="other", status="want"),
                }.items():
                    row = dict(id="abc", title="Title", **fields)
                    ok, state = svc.save_raw_list(name, 0, [row], owner)
                    self.assertTrue(ok)
                    for bad in ([row, {}], [row, dict(row, id=" abc ")], [row] * (LIST_SPECS[name]["max_items"] + 1)):
                        with self.assertRaises(InvalidCollection):
                            svc.save_raw_list(name, 1, bad, owner)
                        self.assertEqual(repo.get_state(name, owner), state)
                        self.assertEqual(svc.read_list(name, owner=owner), state)
                for bad_entry in ({"items": [row, {}]}, {"items": "bad"}, None):
                    self.assertFalse(svc.restore_backup({"watchlist": [], "wishlist": bad_entry}, owner)[0])
                    for name in ("watchlist", "wishlist"):
                        self.assertEqual(repo.get_state(name, owner)["revision"], 1)
                        self.assertEqual(len(svc.read_list(name, owner=owner)["items"]), 1)
                self.assertTrue(svc.save_raw_list("watchlist", 1, [], owner)[0])
                self.assertEqual(repo.get_state("watchlist", owner)["items"], [])

    def test_import_never_evicts_existing_items(self):
        for size, raw, expected in ((499, "New", 200), (499, "A\nB", 422), (500, "New", 422)):
            items = [dict(id=str(n), title=str(n)) for n in range(size)]
            svc, search = Mock(), Mock()
            svc.read_list.return_value = {"items": items, "revision": 3}
            svc.update_list_atomic.side_effect = lambda name, rev, rows, **kw: (True, {"items": rows, "revision": 4})
            search.find_first.return_value = None
            service = ListImportService(collections_service=svc, media_search=search)
            code, result, _ = service.import_list({"target": "watchlist", "raw": raw}, owner="krafen")
            self.assertEqual(code, expected)
            if code == 422:
                self.assertEqual(result["remaining"], 500 - size)
                search.find_first.assert_not_called()
                svc.update_list_atomic.assert_not_called()
            else:
                self.assertEqual(svc.update_list_atomic.call_args.args[2][1:], items)

    def test_collections_service_normalization_cache_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = CollectionsRepository(tmp_path / "krafen.db")
            repo.init_schema_and_seed(
                data_dir=tmp_path,
                seed_sql_path=tmp_path / "seed.sql",
                gdrive_folder_id="",
                normalizers=NORMALIZERS,
            )
            svc = CollectionsService(repo, list_specs=LIST_SPECS)

            ok, saved = svc.save_raw_list(
                "wishlist",
                0,
                [
                    {
                        "id": "w1",
                        "title": "Monitor",
                        "category": "peripheral",
                        "status": "want",
                        "price": 19999.999,
                        "currency": "rub",
                        "link": "javascript:alert(1)",
                        "tags": ["  OLED ", "oled", "Gaming"],
                    },
                ],
                owner="krafen",
            )
            self.assertTrue(ok)
            self.assertEqual(saved["revision"], 1)
            self.assertEqual(len(saved["items"]), 1)
            item = saved["items"][0]
            self.assertEqual(item["link"], "")
            self.assertEqual(item["tags"], ["OLED", "Gaming"])
            self.assertEqual(item["price"], 20000.0)

            cached = svc.read_list("wishlist", use_cache=True, owner="krafen")
            self.assertEqual(cached["revision"], 1)
            self.assertEqual(svc.invalidate_cache(), 1)

    def test_collections_http_contract_via_server_app(self) -> None:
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
            env["ADMIN_PASSWORD"] = "test-admin-pass-123"

            script = """
import json
from fastapi.testclient import TestClient
import server

server.init_storage(force=True)
client = TestClient(server.app, base_url="https://krafen.me", follow_redirects=False)
try:
    gets = {}
    for col in ("watchlist", "gamelist", "setup", "wishlist"):
        r = client.get(f"/api/{col}")
        gets[col] = {
            "status": r.status_code,
            "robots": r.headers.get("x-robots-tag", ""),
            "body": r.json(),
        }

    same_orig = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}
    unauth = client.put("/api/watchlist", headers=same_orig, json={"revision": 0, "items": []})
    login = client.post("/api/admin", headers=same_orig, json={"login": "krafen", "password": "test-admin-pass-123"})
    bad_put = client.put("/api/watchlist", headers=same_orig, json={"revision": 0, "items": "not-a-list"})
    cur_rev = client.get("/api/watchlist").json()["revision"]
    good_put = client.put(
        "/api/watchlist",
        headers=same_orig,
        json={
            "revision": cur_rev,
            "items": [
                {
                    "id": "tt01",
                    "title": "Steins;Gate",
                    "year": "2011",
                    "type": "anime",
                    "status": "watched",
                    "rating": 10,
                }
            ],
        },
    )
    invalid = client.put("/api/watchlist", headers=same_orig, json={"revision": cur_rev + 1, "items": [{}]})
    assert invalid.status_code == 422 and invalid.json()["index"] == 0
    assert client.get("/api/watchlist").json()["revision"] == cur_rev + 1
    conflict_put = client.put("/api/watchlist", headers=same_orig, json={"revision": cur_rev, "items": []})
    print(json.dumps({
        "gets": gets,
        "unauth_status": unauth.status_code,
        "login_status": login.status_code,
        "bad_put_status": bad_put.status_code,
        "bad_put_error": bad_put.json().get("error"),
        "cur_rev": cur_rev,
        "good_put_status": good_put.status_code,
        "good_put_body": good_put.json(),
        "conflict_status": conflict_put.status_code,
        "conflict_error": conflict_put.json().get("error"),
    }))
finally:
    client.close()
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
            for col in ("watchlist", "gamelist", "setup", "wishlist"):
                info = out["gets"][col]
                self.assertEqual(info["status"], 200)
                self.assertIn("noindex", info["robots"])
                self.assertEqual(info["body"]["profile"], "krafen")
                self.assertIsInstance(info["body"]["items"], list)
                self.assertIsInstance(info["body"]["revision"], int)

            self.assertEqual(out["unauth_status"], 401)
            self.assertEqual(out["login_status"], 200)
            self.assertEqual(out["bad_put_status"], 400)
            self.assertEqual(out["bad_put_error"], "items_required")
            self.assertEqual(out["good_put_status"], 200)
            self.assertTrue(out["good_put_body"]["ok"])
            self.assertEqual(out["good_put_body"]["revision"], out["cur_rev"] + 1)
            self.assertEqual(out["conflict_status"], 409)
            self.assertEqual(out["conflict_error"], "revision_conflict")

    def test_krafen_app_architectural_boundaries_and_no_cycles(self) -> None:
        pkg_root = ROOT / "krafen_app"
        for py_file in sorted(pkg_root.rglob("*.py")):
            rel = py_file.relative_to(ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)

            # Никакие модули krafen_app не должны импортировать server.py
            self.assertNotIn("server", imports, f"{rel} must not import server")

            # repositories и services не должны зависеть от fastapi/HTTP
            if "/repositories/" in rel or "/services/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("fastapi"), f"{rel} must not import fastapi ({mod})")

            # Каждый модуль krafen_app должен импортироваться без циклов
            mod_name = rel[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)


if __name__ == "__main__":
    unittest.main()
