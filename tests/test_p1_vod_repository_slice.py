"""Тесты P1 / Среза 5.1: VodRepository, устранение пересечения с CollectionsRepository и HTTP-контракты VOD."""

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
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import LIST_SPECS
from krafen_app.repositories.collections_repository import CollectionsRepository
from krafen_app.repositories.db import db_lock
from krafen_app.repositories.vod_repository import DEFAULT_DRIVE_VODS, DEFAULT_GDRIVE_SEED_FOLDER_ID, VodRepository
from krafen_app.services.collections_service import NORMALIZERS, CollectionsService
from krafen_app.services.wrapped_service import CompositeWrappedSourceProvider, WrappedService


def _sample_vod(
    vod_id: str,
    drive_id: str,
    title: str,
    *,
    sort_key: str | None = None,
    folder_drive_id: str = "",
    chat_drive_id: str = "",
    thumb_drive_id: str = "",
    transcript_drive_id: str = "",
    size_label: str = "1.5 ГБ",
    note: str = "",
    game: str = "IRL",
    duration_s: int = 3600,
    started_at: str = "2026-04-01T18:00:00Z",
) -> dict[str, Any]:
    return {
        "id": vod_id,
        "drive_id": drive_id,
        "title": title,
        "size_label": size_label,
        "note": note,
        "sort_key": sort_key or vod_id,
        "folder_drive_id": folder_drive_id,
        "chat_drive_id": chat_drive_id,
        "thumb_drive_id": thumb_drive_id,
        "meta_drive_id": "",
        "transcript_drive_id": transcript_drive_id,
        "game": game,
        "duration_s": duration_s,
        "started_at": started_at,
    }


class P1VodRepositorySliceTests(unittest.TestCase):
    def test_vod_repository_crud_upsert_conflict_and_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "krafen.db"
            repo = VodRepository(db_path, lock=db_lock)
            repo.init_schema_and_seed()

            # Запись и чтение без утечки sqlite3.Row
            repo.upsert(_sample_vod("2026-02-01_12-00", "drv_old", "Older Stream", note="старая заметка"))
            repo.upsert(
                _sample_vod(
                    "2026-05-01_12-00",
                    "drv_new",
                    "Newer Stream",
                    folder_drive_id="fld_new",
                    chat_drive_id="chat_1",
                    transcript_drive_id="tr_1",
                )
            )
            repo.upsert(_sample_vod("2026-03-15_12-00", "drv_mid", "Middle Stream", folder_drive_id="fld_mid"))

            rows = repo.list_all()
            self.assertEqual([r["id"] for r in rows], ["2026-05-01_12-00", "2026-03-15_12-00", "2026-02-01_12-00"])
            self.assertIs(type(rows[0]), dict)
            self.assertEqual(repo.get_drive_id("2026-05-01_12-00"), "drv_new")
            self.assertIsNone(repo.get_drive_id("missing_id"))

            by_id = repo.get_by_id("2026-05-01_12-00")
            self.assertIsNotNone(by_id)
            self.assertEqual(by_id["transcript_drive_id"], "tr_1")
            self.assertEqual(set(repo.list_folder_indexed().keys()), {"fld_new", "fld_mid"})

            # Обновление существующей записи сохраняет старые непустые поля при пустых входящих
            repo.upsert(
                _sample_vod(
                    "2026-02-01_12-00",
                    "drv_old",
                    "Updated Title",
                    size_label="",
                    note="",
                    duration_s=0,
                    started_at="",
                )
            )
            updated = repo.get_by_id("2026-02-01_12-00")
            self.assertEqual(updated["title"], "Updated Title")
            self.assertEqual(updated["note"], "старая заметка")
            self.assertEqual(updated["size_label"], "1.5 ГБ")
            self.assertEqual(updated["duration_s"], 3600)

            # Дедупликация при смене id у того же drive_id
            repo.upsert(_sample_vod("2026-02-01_12-05", "drv_old", "Renamed Stream ID"))
            self.assertIsNone(repo.get_by_id("2026-02-01_12-00"))
            self.assertEqual(repo.get_drive_id("2026-02-01_12-05"), "drv_old")

            # Удаление
            self.assertTrue(repo.delete_by_id("2026-02-01_12-05"))
            self.assertFalse(repo.delete_by_id("2026-02-01_12-05"))

            # Атомарный sync batch + откат при ошибке
            repo.apply_sync_batch(
                [_sample_vod("2026-06-01_10-00", "drv_batch", "Batch Stream", folder_drive_id="fld_batch")],
                delete_ids=["2026-03-15_12-00"],
            )
            self.assertEqual([r["id"] for r in repo.list_all()], ["2026-06-01_10-00", "2026-05-01_12-00"])

            with self.assertRaises(Exception):
                repo.apply_sync_batch(
                    [
                        _sample_vod("vod_bad_ok", "drv_ok_tmp", "Should Rollback"),
                        {"id": "vod_broken", "drive_id": None, "title": "Fail", "sort_key": "z"},
                    ]
                )
            self.assertIsNone(repo.get_by_id("vod_bad_ok"))

    def test_schema_indexes_legacy_migration_and_historical_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_krafen.db"
            # Старая схема drive_vods без folder/chat/thumb/meta/transcript/game/duration_s/started_at
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE drive_vods (
                        id TEXT PRIMARY KEY,
                        drive_id TEXT NOT NULL UNIQUE,
                        title TEXT NOT NULL,
                        size_label TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT '',
                        sort_key TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO drive_vods (id, drive_id, title, size_label, note, sort_key) VALUES (?, ?, ?, ?, ?, ?)",
                    ("2025-12-31_20-00", "drv_hist", "Historical VOD", "5.0 ГБ", "архив", "2025-12-31_20-00"),
                )
                conn.commit()

            repo = VodRepository(db_path, lock=db_lock)
            repo.init_schema_and_seed(gdrive_folder_id=DEFAULT_GDRIVE_SEED_FOLDER_ID)

            # Историческая запись сохранена и дополнена дефолтными колонками, DEFAULT_DRIVE_VODS не затёрли непустую таблицу
            hist = repo.get_by_id("2025-12-31_20-00")
            self.assertIsNotNone(hist)
            self.assertEqual(hist["title"], "Historical VOD")
            self.assertEqual(hist["note"], "архив")
            self.assertEqual(hist["transcript_drive_id"], "")
            self.assertEqual(hist["duration_s"], 0)
            self.assertEqual(len(repo.list_all()), 1)

            # Проверка колонок и индексов sqlite_autoindex_drive_vods_1 / _2
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                col_names = {r[1] for r in conn.execute("PRAGMA table_info(drive_vods)").fetchall()}
                idx_names = {r[1] for r in conn.execute("PRAGMA index_list(drive_vods)").fetchall()}
            self.assertTrue(
                {
                    "id",
                    "drive_id",
                    "title",
                    "size_label",
                    "note",
                    "sort_key",
                    "folder_drive_id",
                    "chat_drive_id",
                    "thumb_drive_id",
                    "meta_drive_id",
                    "transcript_drive_id",
                    "game",
                    "duration_s",
                    "started_at",
                }.issubset(col_names)
            )
            self.assertIn("sqlite_autoindex_drive_vods_1", idx_names)
            self.assertIn("sqlite_autoindex_drive_vods_2", idx_names)

            # Пустая таблица с дефолтным GDRIVE_FOLDER_ID корректно сидируется DEFAULT_DRIVE_VODS
            seeded_db = Path(tmp) / "seeded.db"
            seeded_repo = VodRepository(seeded_db, lock=db_lock)
            seeded_repo.init_schema_and_seed(gdrive_folder_id=DEFAULT_GDRIVE_SEED_FOLDER_ID)
            self.assertEqual(len(seeded_repo.list_all()), len(DEFAULT_DRIVE_VODS))
            # Повторный вызов идемпотентен
            seeded_repo.init_schema_and_seed(gdrive_folder_id=DEFAULT_GDRIVE_SEED_FOLDER_ID)
            self.assertEqual(len(seeded_repo.list_all()), len(DEFAULT_DRIVE_VODS))

    def test_collections_repository_separation_and_wrapped_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "krafen.db"

            col_repo = CollectionsRepository(db_path, lock=db_lock)
            col_repo.init_schema_and_seed(
                data_dir=data_dir,
                seed_sql_path=data_dir / "missing.sql",
                normalizers=NORMALIZERS,
            )
            # CollectionsRepository больше не создаёт drive_vods и отвечает только за коллекции
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertNotIn("drive_vods", tables)
            self.assertEqual(col_repo.get_wrapped_collection_rows("krafen"), {"watchlist": [], "gamelist": []})

            vod_repo = VodRepository(db_path, lock=db_lock)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            vod_repo.upsert(
                _sample_vod(
                    "2026-07-10_18-00",
                    "drv_w1",
                    "Wrapped VOD",
                    game="Elden Ring",
                    duration_s=5400,
                    started_at="2026-07-10T18:00:00Z",
                )
            )

            col_svc = CollectionsService(col_repo, list_specs=LIST_SPECS)
            col_svc.save_raw_list(
                "watchlist",
                0,
                [
                    {
                        "id": "m1",
                        "title": "Interstellar",
                        "type": "movie",
                        "status": "watched",
                        "rating": 10,
                        "poster": "https://example.com/i.jpg",
                        "year": "2014",
                        "addedAt": 1780000000000,  # 2026
                    }
                ],
                owner="krafen",
            )
            wrapped = WrappedService(CompositeWrappedSourceProvider(col_svc, vod_repo))
            stats = wrapped.get_wrapped_stats(owner="krafen", target_year="2026")
            self.assertEqual(stats["summary"]["total_watched"], 1)
            self.assertEqual(stats["summary"]["vods_count"], 1)
            self.assertEqual(stats["summary"]["total_vod_hours"], 1.5)

    def test_boundaries_no_drive_vods_sql_outside_repositories_and_no_cycles(self) -> None:
        col_repo_src = (ROOT / "krafen_app" / "repositories" / "collections_repository.py").read_text(encoding="utf-8")
        self.assertNotIn("drive_vods", col_repo_src)
        self.assertNotIn("DEFAULT_DRIVE_VODS", col_repo_src)

        srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
        for pattern in ("FROM drive_vods", "INTO drive_vods", "DELETE FROM drive_vods", "PRAGMA table_info(drive_vods)"):
            self.assertNotIn(pattern, srv_src, f"Raw drive_vods SQL remained in server.py: {pattern}")

        wrapped_tree = ast.parse((ROOT / "krafen_app" / "services" / "wrapped_service.py").read_text(encoding="utf-8"))
        vod_repo_tree = ast.parse((ROOT / "krafen_app" / "repositories" / "vod_repository.py").read_text(encoding="utf-8"))
        for label, tree in (("wrapped_service.py", wrapped_tree), ("vod_repository.py", vod_repo_tree)):
            mods: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods.append(node.module)
            self.assertNotIn("server", mods, f"{label} must not import server")
            for m in mods:
                self.assertFalse(m.startswith("fastapi"), f"{label} must not import fastapi ({m})")
            if label == "wrapped_service.py":
                self.assertNotIn("krafen_app.repositories.collections_repository", mods)
                self.assertNotIn("krafen_app.repositories.vod_repository", mods)

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

    def test_vod_http_contracts_preserved_via_server_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            data_dir = Path(tmp) / "data"
            record_dir = Path(tmp) / "vods"
            env["VOD_ENABLED"] = "1"
            env["DATA_DIR"] = str(data_dir)
            env["RECORD_DIR"] = str(record_dir)
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["TWITCH_PUSH_POLL"] = "0"
            env["GDRIVE_FOLDER_ID"] = ""
            env["IPINFO_TOKEN"] = ""
            env["TELEGRAM_BOT_TOKEN"] = ""
            env["ADMIN_PASSWORD"] = "vod-test-pass-123"

            local_vod = record_dir / "2026-08-02_19-00"
            local_vod.mkdir(parents=True, exist_ok=True)
            (local_vod / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
            (local_vod / "chat.jsonl").write_text('{"offset_s": 5, "user": "u1", "msg": "hi"}\n', encoding="utf-8")
            (local_vod / "transcript.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nПривет\n", encoding="utf-8")
            (local_vod / "meta.json").write_text(json.dumps({"title": "Local Stream", "game": "DOOM", "duration_s": 1200}), encoding="utf-8")

            script = """
import json
from fastapi.testclient import TestClient
import server

with TestClient(server.app, base_url="https://krafen.me") as client:
    server._vod_repo.upsert({
        "id": "2026-08-01_15-00",
        "drive_id": "1AbCdEfGhIjKlMnOpQrStUvWx",
        "title": "Drive Early VOD",
        "size_label": "2.1 ГБ",
        "note": "drive note",
        "sort_key": "2026-08-01_15-00",
        "folder_drive_id": "1FldAbCdEfGhIjKlMn",
        "chat_drive_id": "",
        "thumb_drive_id": "",
        "meta_drive_id": "",
        "transcript_drive_id": "",
        "game": "Balatro",
        "duration_s": 1800,
        "started_at": "2026-08-01T15:00:00Z",
    })
    server._vod_repo.upsert({
        "id": "2026-08-03_21-00",
        "drive_id": "1ZyXwVuTsRqPoNmLkJiHgFeDc",
        "title": "Drive Latest VOD",
        "size_label": "4.2 ГБ",
        "note": "",
        "sort_key": "2026-08-03_21-00",
        "folder_drive_id": "1FldZyXwVuTsRqPoNm",
        "chat_drive_id": "",
        "thumb_drive_id": "",
        "meta_drive_id": "",
        "transcript_drive_id": "",
        "game": "Hades",
        "duration_s": 7200,
        "started_at": "2026-08-03T21:00:00Z",
    })

    vods_resp = client.get("/api/vods")
    vods = vods_resp.json()["vods"]
    chat_local = client.get("/api/vods/2026-08-02_19-00/chat")
    chat_missing = client.get("/api/vods/2026-08-01_15-00/chat")
    tr_local = client.get("/api/vods/2026-08-02_19-00/transcript")
    tr_drive_empty = client.get("/api/vods/2026-08-01_15-00/transcript")
    stream_head = client.head("/api/vods/2026-08-02_19-00/stream")
    stream_missing = client.get("/api/vods/no_such_vod/stream")
    bad_id = client.get("/api/vods/bad..id/chat")
    wrapped_resp = client.get("/api/wrapped")

print(json.dumps({
    "vods_status": vods_resp.status_code,
    "vod_ids": [v["id"] for v in vods],
    "chat_local_status": chat_local.status_code,
    "chat_missing_status": chat_missing.status_code,
    "tr_local_cues": tr_local.json()["cues"],
    "tr_drive_empty_cues": tr_drive_empty.json()["cues"],
    "stream_head_status": stream_head.status_code,
    "stream_missing_status": stream_missing.status_code,
    "bad_id_status": bad_id.status_code,
    "wrapped_status": wrapped_resp.status_code,
    "wrapped_vods_count": wrapped_resp.json()["summary"]["vods_count"],
    "wrapped_vod_hours": wrapped_resp.json()["summary"]["total_vod_hours"],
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
            self.assertEqual(out["vods_status"], 200)
            self.assertEqual(out["vod_ids"], ["2026-08-03_21-00", "2026-08-02_19-00", "2026-08-01_15-00"])
            self.assertEqual(out["chat_local_status"], 200)
            self.assertEqual(out["chat_missing_status"], 404)
            self.assertEqual(len(out["tr_local_cues"]), 1)
            self.assertEqual(out["tr_drive_empty_cues"], [])
            self.assertEqual(out["stream_head_status"], 200)
            self.assertEqual(out["stream_missing_status"], 404)
            self.assertEqual(out["bad_id_status"], 404)
            self.assertEqual(out["wrapped_status"], 200)
            self.assertEqual(out["wrapped_vods_count"], 2)
            self.assertEqual(out["wrapped_vod_hours"], 2.5)


if __name__ == "__main__":
    unittest.main()
