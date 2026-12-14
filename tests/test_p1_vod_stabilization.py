"""Стабилизационные тесты VOD: containment/symlink, AdminService-кэши, атомарные overrides и reset-thumb."""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

from krafen_app.config import MIME, load_settings
from krafen_app.core.cache import ApiCache
from krafen_app.integrations.ffmpeg import FFmpegClient
from krafen_app.repositories.analytics_repository import AnalyticsRepository
from krafen_app.repositories.collections_repository import CollectionsRepository
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.suggestions_repository import SuggestionsRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.admin_service import AdminService, dir_usage_stats
from krafen_app.services.analytics_service import AnalyticsService
from krafen_app.services.collections_service import NORMALIZERS, CollectionsService
from krafen_app.services.gdrive_service import GDriveService
from krafen_app.services.suggestions_service import SuggestionsService
from krafen_app.services.vod_assets_service import VodAssetsService
from krafen_app.services.vod_service import VodService, is_contained_dir, is_contained_regular_file, is_contained_write_target
from krafen_app.services.vod_stream_service import VodStreamService
from krafen_app.services.vod_thumbnail_service import VodThumbFile, VodThumbnailService

ROOT = Path(__file__).resolve().parent.parent


def _make_fake_jpeg(size: int = 1600, tag: bytes = b"STAB") -> bytes:
    pad = max(1, size - 10)
    return b"\xff\xd8\xff\xe0" + tag[:4].ljust(4, b"0") + (b"\x42" * pad) + b"\xff\xd9"


class _FakeProc:
    def __init__(self, out_path: Path, payload: bytes) -> None:
        self.returncode = 0
        self._out_path = out_path
        self._payload = payload

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        self._out_path.write_bytes(self._payload)
        return b"", b""

    def poll(self) -> int:
        return self.returncode

    def kill(self) -> None:
        pass


class _StubGDrive:
    def __init__(self, thumb_bytes: bytes | None = None) -> None:
        self._thumb = thumb_bytes or _make_fake_jpeg(1700, b"DRIV")

    def is_unreachable(self) -> bool:
        return False

    def download_small_bytes(self, drive_id: str, max_bytes: int = 4 * 1024 * 1024) -> bytes | None:
        return self._thumb

    def resolve_direct_url(self, drive_id: str) -> str | None:
        return None

    def fetch_thumbnail_image(
        self, drive_id: str, *, thumb_drive_id: str = "", max_bytes: int = 4 * 1024 * 1024
    ) -> bytes | None:
        return self._thumb

    def open_stream(self, drive_id: str, *, method: str = "GET", range_header: str = "") -> Any:
        raise RuntimeError("unused in stub")


class P1VodStabilizationTests(unittest.TestCase):
    def _make_settings(self, tmp_path: Path) -> Any:
        data_dir = tmp_path / "data"
        rec_dir = tmp_path / "vods"
        data_dir.mkdir(parents=True, exist_ok=True)
        rec_dir.mkdir(parents=True, exist_ok=True)
        base = load_settings(ROOT)
        return type(base)(
            **{
                **base.__dict__,
                "vod_enabled": True,
                "data_dir": data_dir,
                "db_path": data_dir / "krafen.db",
                "auth_db_path": data_dir / "auth.db",
                "analytics_db_path": data_dir / "analytics.db",
                "thumb_cache_dir": data_dir / "vod_thumbs",
                "chat_cache_dir": data_dir / "vod_chats",
                "img_cache_dir": data_dir / "img_cache",
                "record_dir": rec_dir,
            }
        )

    def test_containment_guards_unsafe_ids_and_mocked_symlink_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            settings = self._make_settings(tpath)
            kv_repo = KVRepository(lambda: settings.auth_db_path)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1_700_000_000)
            vod_repo = VodRepository(lambda: settings.db_path)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)
            stream_svc = VodStreamService(vod_svc, _StubGDrive(), mime_map=MIME)

            # Обычный локальный VOD в RECORD_DIR
            vod_dir = settings.record_dir / "2026-11-01_18-00"
            vod_dir.mkdir(parents=True, exist_ok=True)
            video_file = vod_dir / "video.mp4"
            video_file.write_bytes(b"0123456789ABCDEF")
            (vod_dir / "meta.json").write_text(json.dumps({"title": "Safe Local VOD"}), encoding="utf-8")

            self.assertEqual(vod_svc.find_local_vod("2026-11-01_18-00"), vod_dir)
            self.assertEqual(vod_svc.resolve_video_file(vod_dir, "video.mp4"), video_file)
            self.assertTrue(is_contained_dir(settings.record_dir, vod_dir))
            self.assertTrue(is_contained_regular_file(settings.record_dir, video_file))
            self.assertTrue(is_contained_write_target(settings.record_dir, vod_dir / "thumb.jpg"))

            # Небезопасные имена и Path Traversal
            for bad_id in ("", "../outside", "..", "a/b", "a\\b", ".hidden", "vod\x00x"):
                self.assertIsNone(vod_svc.find_local_vod(bad_id))
                self.assertIsNone(vod_svc.resolve_thumb_upload_target(bad_id))
                self.assertEqual(vod_svc.save_client_thumb(bad_id, _make_fake_jpeg())[0], 404)
            self.assertIsNone(vod_svc.resolve_video_file(vod_dir, "../secret.mp4"))
            outside = tpath / "outside.mp4"
            outside.write_bytes(b"OUTSIDE")
            self.assertFalse(is_contained_regular_file(settings.record_dir, outside))
            self.assertFalse(is_contained_write_target(settings.record_dir, outside))

            # Сохранение клиентского превью разрешено внутри RECORD_DIR и запрещено при symlink цели/папки
            ok_st, _ = vod_svc.save_client_thumb("2026-11-01_18-00", _make_fake_jpeg(1600, b"SAFE"))
            self.assertEqual(ok_st, 200)
            self.assertTrue((vod_dir / "thumb.jpg").is_file())

            # Имитация symlink для проверки поведения даже в среде без привилегий Win32 symlink
            orig_is_symlink = Path.is_symlink

            def _fake_symlink_folder(p: Path) -> bool:
                return True if p == vod_dir else orig_is_symlink(p)

            with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_symlink_folder):
                self.assertFalse(is_contained_dir(settings.record_dir, vod_dir))
                self.assertIsNone(vod_svc.find_local_vod("2026-11-01_18-00"))
                self.assertIsNone(vod_svc.resolve_video_file(vod_dir, "video.mp4"))
                self.assertIsNone(vod_svc.resolve_thumb_upload_target("2026-11-01_18-00"))
                self.assertEqual(
                    vod_svc.save_client_thumb("2026-11-01_18-00", _make_fake_jpeg(), force_override=True)[0],
                    404,
                )
                self.assertEqual(stream_svc.open_vod_stream("2026-11-01_18-00").status_code, 404)

    def test_real_os_symlinks_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            settings = self._make_settings(tpath)
            kv_repo = KVRepository(lambda: settings.auth_db_path)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1_700_000_000)
            vod_repo = VodRepository(lambda: settings.db_path)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)
            stream_svc = VodStreamService(vod_svc, _StubGDrive(), mime_map=MIME)

            outside_dir = tpath / "outside_dir"
            outside_dir.mkdir(parents=True, exist_ok=True)
            outside_video = outside_dir / "secret.mp4"
            outside_video.write_bytes(b"SECRET_BYTES")
            outside_thumb = outside_dir / "secret_thumb.jpg"

            sym_vod_file_dir = settings.record_dir / "2026-11-02_sym_file"
            sym_vod_file_dir.mkdir(parents=True, exist_ok=True)
            (sym_vod_file_dir / "meta.json").write_text(json.dumps({"title": "Sym File"}), encoding="utf-8")

            sym_parent_dir = settings.record_dir / "2026-11-02_sym_parent"
            try:
                os.symlink(outside_video, sym_vod_file_dir / "video.mp4")
                os.symlink(outside_thumb, sym_vod_file_dir / "thumb.jpg")
                os.symlink(outside_dir, sym_parent_dir, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"OS denied symlink creation in test environment: {exc}")

            # 1) symlink файла внутри RECORD_DIR наружу -> запрещён для чтения и записи
            self.assertIsNone(vod_svc.resolve_video_file(sym_vod_file_dir, "video.mp4"))
            self.assertEqual(stream_svc.open_vod_stream("2026-11-02_sym_file").status_code, 404)
            self.assertIsNone(vod_svc.resolve_thumb_upload_target("2026-11-02_sym_file"))
            self.assertEqual(vod_svc.save_client_thumb("2026-11-02_sym_file", _make_fake_jpeg())[0], 404)
            self.assertFalse(outside_thumb.exists())

            # 2) symlink родительской директории -> запрещён для find_local_vod и каталога
            self.assertIsNone(vod_svc.find_local_vod("2026-11-02_sym_parent"))
            ids = [v["id"] for v in vod_svc.list_vods(include_hidden=True)]
            self.assertNotIn("2026-11-02_sym_parent", ids)

    def test_admin_vod_cache_stats_cleanup_and_regeneration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            settings = self._make_settings(tpath)
            kv_repo = KVRepository(lambda: settings.auth_db_path)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1_700_000_000)
            vod_repo = VodRepository(lambda: settings.db_path)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            col_repo = CollectionsRepository(lambda: settings.db_path)
            col_repo.init_schema_and_seed(
                data_dir=settings.data_dir,
                seed_sql_path=settings.data_dir / "missing_seed.sql",
                gdrive_folder_id="",
                normalizers=NORMALIZERS,
            )
            col_svc = CollectionsService(col_repo)
            sug_repo = SuggestionsRepository(lambda: settings.db_path)
            sug_svc = SuggestionsService(sug_repo, collections_service=col_svc)
            ana_repo = AnalyticsRepository(lambda: settings.analytics_db_path)
            ana_repo.init_schema()
            ana_svc = AnalyticsService(ana_repo)
            api_cache = ApiCache()
            gdrive_stub = _StubGDrive(_make_fake_jpeg(1800, b"DRIV"))
            vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)
            ffmpeg_client = FFmpegClient(which_fn=lambda _: None)
            thumb_svc = VodThumbnailService(
                vod_svc, ffmpeg_client, gdrive_stub, settings_provider=lambda: settings, mime_map=MIME
            )
            assets_svc = VodAssetsService(vod_svc, gdrive_stub, settings_provider=lambda: settings, mime_map=MIME)
            admin_svc = AdminService(
                settings_provider=lambda: settings,
                analytics_service=ana_svc,
                collections_service=col_svc,
                suggestions_service=sug_svc,
                vod_service=vod_svc,
                gdrive_service=GDriveService(gdrive_stub, vod_repo, settings_provider=lambda: settings),  # type: ignore[arg-type]
                auth_repo=kv_repo,
                kv_repo=kv_repo,
                api_cache=api_cache,
                rate_buckets_count_fn=lambda: 0,
                recorder_alive_fn=lambda: False,
                send_tg_message_fn=lambda _: (True, "ok"),
                vod_thumbnail_service=thumb_svc,
            )

            # Исходный локальный VOD с пользовательской обложкой, чатом, транскриптом и видео — НЕ должен удаляться!
            local_vod = settings.record_dir / "2026-11-03_local_keep"
            local_vod.mkdir(parents=True, exist_ok=True)
            (local_vod / "meta.json").write_text(
                json.dumps({"title": "Keep Me", "thumb_file": "user_cover.jpg"}), encoding="utf-8"
            )
            (local_vod / "user_cover.jpg").write_bytes(_make_fake_jpeg(1500, b"COVR"))
            (local_vod / "video.mp4").write_bytes(b"RAW_VIDEO_KEEP")
            (local_vod / "chat.jsonl").write_text('{"msg":"keep"}\n', encoding="utf-8")
            (local_vod / "transcript.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nKeep\n", encoding="utf-8")

            # Фактические кэши Drive в data/vod_thumbs и data/vod_chats + временные .tmp файлы
            settings.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
            settings.chat_cache_dir.mkdir(parents=True, exist_ok=True)
            t1 = settings.thumb_cache_dir / "2026-11-04_drive.jpg"
            t2_leg = settings.thumb_cache_dir / "thumb_2026-11-04_leg.jpg"
            t_tmp = settings.thumb_cache_dir / ".2026-11-04_drive.abcd.jpg"
            t1.write_bytes(b"A" * 1200)
            t2_leg.write_bytes(b"B" * 800)
            t_tmp.write_bytes(b"T" * 500)

            c1 = settings.chat_cache_dir / "2026-11-04_drive.jsonl"
            c2_vtt = settings.chat_cache_dir / "sub_2026-11-04_drive.vtt"
            c_tmp = settings.chat_cache_dir / ".tmp_partial.jsonl"
            c1.write_text('{"msg":"hello"}\n', encoding="utf-8")
            c2_vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n", encoding="utf-8")
            c_tmp.write_text("temp", encoding="utf-8")

            stats = admin_svc.get_storage_statistics()["caches"]
            self.assertEqual(stats["vod_thumbs"], {"count": 2, "bytes": 2000})
            self.assertEqual(dir_usage_stats(settings.thumb_cache_dir, "*.jpg"), stats["vod_thumbs"])
            self.assertEqual(stats["vod_chats"]["count"], 2)
            self.assertEqual(stats["vod_chats"]["bytes"], c1.stat().st_size + c2_vtt.stat().st_size)

            # Выборочная очистка thumbs
            api_cache.set("vods", 60.0, 200, {"vods": []})
            res_th = admin_svc.clear_cache("thumbs")
            self.assertEqual(res_th["removed"], 2)
            self.assertFalse(t1.exists())
            self.assertFalse(t2_leg.exists())
            self.assertTrue(t_tmp.exists())  # .tmp не трогается
            self.assertIsNone(api_cache.get("vods"))

            # Выборочная очистка chats (JSONL + VTT)
            res_ch = admin_svc.clear_cache("chats")
            self.assertEqual(res_ch["removed"], 2)
            self.assertFalse(c1.exists())
            self.assertFalse(c2_vtt.exists())
            self.assertTrue(c_tmp.exists())

            # Повторное создание и all_caches
            t1.write_bytes(b"A" * 1200)
            c1.write_text('{"msg":"again"}\n', encoding="utf-8")
            c2_vtt.write_text("WEBVTT\n", encoding="utf-8")
            res_all = admin_svc.clear_cache("all_caches")
            self.assertGreaterEqual(res_all["removed"], 3)
            self.assertFalse(t1.exists())
            self.assertFalse(c1.exists())
            self.assertFalse(c2_vtt.exists())

            # Пользовательские файлы в RECORD_DIR полностью сохранены!
            self.assertTrue((local_vod / "meta.json").is_file())
            self.assertTrue((local_vod / "user_cover.jpg").is_file())
            self.assertTrue((local_vod / "video.mp4").is_file())
            self.assertTrue((local_vod / "chat.jsonl").is_file())
            self.assertTrue((local_vod / "transcript.vtt").is_file())

            # Повторная генерация кэша после очистки работает штатно
            vod_svc.upsert_vod(
                {
                    "id": "2026-11-04_drive",
                    "drive_id": "1DriveCacheRegen1",
                    "title": "Regen Drive VOD",
                    "size_label": "1.0 ГБ",
                    "note": "",
                    "sort_key": "2026-11-04_drive",
                    "folder_drive_id": "",
                    "chat_drive_id": "1ChatFileDrive01",
                    "thumb_drive_id": "1ThumbFileDrive01",
                    "meta_drive_id": "",
                    "transcript_drive_id": "",
                    "game": "",
                    "duration_s": 100,
                    "started_at": "",
                }
            )
            regen_thumb = thumb_svc.get_thumbnail("2026-11-04_drive")
            self.assertIsInstance(regen_thumb, VodThumbFile)
            self.assertTrue(t1.is_file())
            regen_chat = assets_svc.get_chat_asset("2026-11-04_drive")
            self.assertIsNotNone(getattr(regen_chat, "file_path", None))
            self.assertTrue(c1.is_file())

    def test_atomic_vod_overrides_concurrency_rollback_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._make_settings(Path(tmp))
            kv_repo = KVRepository(lambda: settings.auth_db_path)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1_700_000_000)
            vod_repo = VodRepository(lambda: settings.db_path)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings, now_fn=lambda: 5000.0)

            # Заранее сохранённый override не должен потеряться
            vod_svc.override_vod({"vod_id": "2026-11-00_existing", "custom_title": "Existing Title", "hidden": False})

            # 1) Одновременная запись разных VOD из 8 потоков -> ни одно обновление не теряется
            target_ids = [f"2026-11-05_vod_{idx:02d}" for idx in range(24)]

            def _write_distinct(vid: str) -> tuple[int, dict[str, Any], str]:
                return vod_svc.override_vod({"vod_id": vid, "custom_title": f"Title {vid}", "custom_note": "Note", "hidden": True})

            with ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(_write_distinct, target_ids))
            self.assertTrue(all(st == 200 for st, _, _ in outcomes))

            stored = kv_repo.read_vod_overrides()
            self.assertIn("2026-11-00_existing", stored)
            self.assertEqual(stored["2026-11-00_existing"]["custom_title"], "Existing Title")
            for vid in target_ids:
                self.assertEqual(stored[vid]["custom_title"], f"Title {vid}")
                self.assertEqual(stored[vid]["custom_note"], "Note")
                self.assertTrue(stored[vid]["hidden"])

            # 2) Одновременное обновление одного VOD (custom_title, custom_note, hidden)
            shared_vid = "2026-11-06_shared"

            def _toggle(i: int) -> tuple[int, dict[str, Any], str]:
                if i % 3 == 0:
                    return vod_svc.update_vod_override_fields(shared_vid, custom_title=f"T-{i}")
                if i % 3 == 1:
                    return vod_svc.update_vod_override_fields(shared_vid, custom_note=f"N-{i}")
                return vod_svc.set_vod_visibility(shared_vid, hidden=bool(i % 2))

            with ThreadPoolExecutor(max_workers=6) as pool:
                same_outcomes = list(pool.map(_toggle, range(18)))
            self.assertTrue(all(st == 200 for st, _, _ in same_outcomes))

            # Повторное чтение через новый экземпляр KVRepository
            fresh_kv = KVRepository(lambda: settings.auth_db_path)
            reloaded = fresh_kv.read_vod_overrides()
            self.assertIn(shared_vid, reloaded)
            self.assertTrue(reloaded[shared_vid]["custom_title"].startswith("T-"))
            self.assertTrue(reloaded[shared_vid]["custom_note"].startswith("N-"))

            # 3) Rollback при ошибке mutator сохраняет прежнее состояние БД
            before_err = fresh_kv.read_vod_overrides()

            def _failing_mutator(cur: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
                cur["2026-11-00_existing"] = {"custom_title": "CORRUPTED"}
                raise RuntimeError("simulated DB failure")

            with self.assertRaises(RuntimeError):
                kv_repo.update_vod_overrides(_failing_mutator)
            self.assertEqual(fresh_kv.read_vod_overrides(), before_err)

    def test_reset_vod_thumbs_generated_vs_overrides_and_cache_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._make_settings(Path(tmp))
            kv_repo = KVRepository(lambda: settings.auth_db_path)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1_700_000_000)
            vod_repo = VodRepository(lambda: settings.db_path)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            api_cache = ApiCache()
            vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)

            gen_counter = {"n": 0}

            def _mock_popen(cmd: list[str], **kw: Any) -> _FakeProc:
                gen_counter["n"] += 1
                return _FakeProc(Path(cmd[-1]), _make_fake_jpeg(1650, f"G{gen_counter['n']}".encode()))

            ffmpeg_client = FFmpegClient(which_fn=lambda _: "mock-ffmpeg", popen_factory=_mock_popen)
            gdrive_stub = _StubGDrive(_make_fake_jpeg(1750, b"DRIV"))
            thumb_svc = VodThumbnailService(
                vod_svc,
                ffmpeg_client,
                gdrive_stub,
                settings_provider=lambda: settings,
                mime_map=MIME,
                invalidate_cache_fn=api_cache.invalidate,
            )

            # A) Локальный VOD со сгенерированной FFmpeg миниатюрой -> должен сбрасываться и пересоздаваться
            v_gen = settings.record_dir / "2026-11-07_local_gen"
            v_gen.mkdir(parents=True, exist_ok=True)
            (v_gen / "video.mp4").write_bytes(b"VID")
            (v_gen / "meta.json").write_text(json.dumps({"title": "Generated Local", "duration_s": 60}), encoding="utf-8")

            res1 = thumb_svc.get_thumbnail("2026-11-07_local_gen")
            self.assertIsInstance(res1, VodThumbFile)
            self.assertTrue((v_gen / "thumb.jpg").is_file())
            self.assertEqual(vod_svc.get_thumb_source("2026-11-07_local_gen"), "generated")

            api_cache.set("vods", 60.0, 200, {"vods": []})
            st_r, body_r, _ = thumb_svc.reset_thumbnail("2026-11-07_local_gen")
            self.assertEqual(st_r, 200)
            self.assertEqual(body_r["removed"], 1)
            self.assertFalse((v_gen / "thumb.jpg").exists())
            self.assertIsNone(api_cache.get("vods"))

            # Повторная генерация после сброса
            res2 = thumb_svc.get_thumbnail("2026-11-07_local_gen")
            self.assertIsInstance(res2, VodThumbFile)
            self.assertEqual(gen_counter["n"], 2)

            # Если пользователь загрузил кастомную обложку поверх — reset-thumb НЕ удаляет её
            user_upload = _make_fake_jpeg(1900, b"USER")
            self.assertEqual(
                thumb_svc.save_uploaded_thumbnail("2026-11-07_local_gen", user_upload, force_override=True)[0],
                200,
            )
            self.assertEqual(vod_svc.get_thumb_source("2026-11-07_local_gen"), "uploaded")
            st_u, body_u, _ = thumb_svc.reset_thumbnail("2026-11-07_local_gen")
            self.assertEqual((st_u, body_u["removed"]), (200, 0))
            self.assertEqual((v_gen / "thumb.jpg").read_bytes(), user_upload)

            # B) Локальный VOD с custom thumb_file в meta.json -> НЕ удаляется при reset-thumb и "all"
            v_meta = settings.record_dir / "2026-11-08_meta_cover"
            v_meta.mkdir(parents=True, exist_ok=True)
            (v_meta / "video.mp4").write_bytes(b"VID")
            custom_cover = _make_fake_jpeg(1600, b"META")
            (v_meta / "my_poster.jpg").write_bytes(custom_cover)
            (v_meta / "meta.json").write_text(
                json.dumps({"title": "Meta Cover", "thumb_file": "my_poster.jpg"}), encoding="utf-8"
            )
            st_m, body_m, _ = thumb_svc.reset_thumbnail("2026-11-08_meta_cover")
            self.assertEqual((st_m, body_m["removed"]), (200, 0))
            self.assertEqual((v_meta / "my_poster.jpg").read_bytes(), custom_cover)

            # C) Drive-кэш -> сбрасывается и пересоздаётся, но custom override локальный при reset("all") сохраняется
            vod_svc.upsert_vod(
                {
                    "id": "2026-11-09_drive_rst",
                    "drive_id": "1DriveResetTest1",
                    "title": "Drive Reset",
                    "size_label": "1.0 ГБ",
                    "note": "",
                    "sort_key": "2026-11-09_drive_rst",
                    "folder_drive_id": "",
                    "chat_drive_id": "",
                    "thumb_drive_id": "1ThumbReset1",
                    "meta_drive_id": "",
                    "transcript_drive_id": "",
                    "game": "",
                    "duration_s": 300,
                    "started_at": "",
                }
            )
            self.assertIsInstance(thumb_svc.get_thumbnail("2026-11-09_drive_rst"), VodThumbFile)
            self.assertTrue(vod_svc.has_cached_thumb("2026-11-09_drive_rst"))
            api_cache.set("vods", 60.0, 200, {"vods": []})
            st_all, body_all, _ = thumb_svc.reset_thumbnail("all")
            self.assertEqual(st_all, 200)
            self.assertEqual(body_all["removed"], 1)  # только Drive-кэш; v_gen ("uploaded") и v_meta сохранёны!
            self.assertIsNone(api_cache.get("vods"))
            self.assertEqual((v_gen / "thumb.jpg").read_bytes(), user_upload)
            self.assertEqual((v_meta / "my_poster.jpg").read_bytes(), custom_cover)

    def test_admin_reset_vod_thumbs_fallback_without_thumb_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            settings = self._make_settings(tpath)
            kv_repo = KVRepository(lambda: settings.auth_db_path)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1_700_000_000)
            vod_repo = VodRepository(lambda: settings.db_path)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            col_repo = CollectionsRepository(lambda: settings.db_path)
            col_repo.init_schema_and_seed(
                data_dir=settings.data_dir,
                seed_sql_path=settings.data_dir / "missing_seed.sql",
                gdrive_folder_id="",
                normalizers=NORMALIZERS,
            )
            col_svc = CollectionsService(col_repo)
            sug_svc = SuggestionsService(SuggestionsRepository(lambda: settings.db_path), collections_service=col_svc)
            ana_repo = AnalyticsRepository(lambda: settings.analytics_db_path)
            ana_repo.init_schema()
            ana_svc = AnalyticsService(ana_repo)
            api_cache = ApiCache()
            gdrive_stub = _StubGDrive(_make_fake_jpeg(1800, b"DRIV"))
            vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)
            admin_svc = AdminService(
                settings_provider=lambda: settings,
                analytics_service=ana_svc,
                collections_service=col_svc,
                suggestions_service=sug_svc,
                vod_service=vod_svc,
                gdrive_service=GDriveService(gdrive_stub, vod_repo, settings_provider=lambda: settings),  # type: ignore[arg-type]
                auth_repo=kv_repo,
                kv_repo=kv_repo,
                api_cache=api_cache,
                rate_buckets_count_fn=lambda: 0,
                recorder_alive_fn=lambda: False,
                send_tg_message_fn=lambda _: (True, "ok"),
                vod_thumbnail_service=None,
            )

            # 1) Некорректный vod_id -> 400 и кэш не инвалидируется
            api_cache.set("vods", 60.0, 200, {"vods": ["keep"]})
            st_bad, body_bad, _ = admin_svc.reset_vod_thumbs("../evil")
            self.assertEqual((st_bad, body_bad["error"]), (400, "invalid_vod_id"))
            self.assertEqual(api_cache.get("vods"), (200, {"vods": ["keep"]}))

            # 2) Неуспешный статус от VodService.reset_vod_thumbs -> кэш не инвалидируется
            with mock.patch.object(vod_svc, "reset_vod_thumbs", return_value=(500, {"error": "reset_failed"}, "")):
                st_err, body_err, _ = admin_svc.reset_vod_thumbs("2026-11-11_fallback")
            self.assertEqual((st_err, body_err["error"]), (500, "reset_failed"))
            self.assertEqual(api_cache.get("vods"), (200, {"vods": ["keep"]}))

            # 3) Успешный сброс одного VOD в fallback-ветке: держит lock во время сброса, освобождает его и инвалидирует кэш
            v_local = settings.record_dir / "2026-11-11_fallback"
            v_local.mkdir(parents=True, exist_ok=True)
            (v_local / "video.mp4").write_bytes(b"VID")
            (v_local / "meta.json").write_text(json.dumps({"title": "Fallback VOD"}), encoding="utf-8")
            (v_local / "thumb.jpg").write_bytes(_make_fake_jpeg(1600, b"FGEN"))
            vod_svc.mark_thumb_source("2026-11-11_fallback", "generated")
            cached_thumb = vod_svc.resolve_thumb_cache_path("2026-11-11_fallback")
            cached_thumb.parent.mkdir(parents=True, exist_ok=True)
            cached_thumb.write_bytes(_make_fake_jpeg(1600, b"FCAC"))

            lock = vod_svc.get_thumb_lock("2026-11-11_fallback")
            orig_reset = vod_svc.reset_vod_thumbs
            lock_state_inside: list[bool] = []

            def _spy_reset(raw_id: Any) -> tuple[int, dict[str, Any], str]:
                lock_state_inside.append(lock.locked())
                return orig_reset(raw_id)

            with mock.patch.object(vod_svc, "reset_vod_thumbs", side_effect=_spy_reset):
                st_ok, body_ok, _ = admin_svc.reset_vod_thumbs("2026-11-11_fallback")

            self.assertEqual((st_ok, body_ok["removed"]), (200, 2))
            self.assertEqual(lock_state_inside, [True])
            self.assertFalse(lock.locked())
            self.assertFalse((v_local / "thumb.jpg").exists())
            self.assertFalse(cached_thumb.exists())
            self.assertIsNone(api_cache.get("vods"))

    def test_end_to_end_http_vod_stabilization_and_boundaries(self) -> None:
        # 1) Проверка архитектурных границ: нет SQL в services, нет циклов и серверного импорта
        sql_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )
        for rel in (
            "krafen_app/services/vod_service.py",
            "krafen_app/services/vod_thumbnail_service.py",
            "krafen_app/services/vod_assets_service.py",
            "krafen_app/services/admin_service.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in ("server", "sqlite3", "fastapi"):
                    self.fail(f"{rel} must not import {node.module}")
                if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                    self.fail(f"SQL call in {rel}: .{node.attr}()")
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_re.search(node.value):
                    self.fail(f"SQL literal in {rel}")

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

        # 2) Полный изолированный HTTP-цикл в subprocess TestClient
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            data_dir = tpath / "data"
            record_dir = tpath / "vods"
            local_vod = record_dir / "2026-11-10_http_stab"
            local_vod.mkdir(parents=True, exist_ok=True)
            (local_vod / "video.mp4").write_bytes(b"0123456789ABCDEF")
            (local_vod / "meta.json").write_text(json.dumps({"title": "HTTP Stab"}), encoding="utf-8")

            env = os.environ.copy()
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
            env["ADMIN_PASSWORD"] = "stab-pass-123"

            script = """
import json
from fastapi.testclient import TestClient
import server

hdrs = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}
fake_jpg = b"\\xff\\xd8\\xff\\xe0HTTP" + (b"\\x42" * 1600) + b"\\xff\\xd9"

with TestClient(server.app, base_url="https://krafen.me") as client:
    # Drive cache + chat cache для проверки очистки через HTTP
    t_cache = server._vod_service.resolve_thumb_cache_path("2026-11-10_drive_http")
    t_cache.parent.mkdir(parents=True, exist_ok=True)
    t_cache.write_bytes(fake_jpg)
    c_cache = server._SETTINGS.chat_cache_dir / "2026-11-10_drive_http.jsonl"
    c_cache.parent.mkdir(parents=True, exist_ok=True)
    c_cache.write_text('{"msg":"ok"}\\n', encoding="utf-8")

    # Имитация локальной FFmpeg-генерации для сброса
    local_thumb = server._vod_service.find_local_vod("2026-11-10_http_stab") / "thumb.jpg"
    local_thumb.write_bytes(fake_jpg)
    server._vod_service.mark_thumb_source("2026-11-10_http_stab", "generated")

    r_vods = client.get("/api/vods")
    r_stream = client.get("/api/vods/2026-11-10_http_stab/stream", headers={"Range": "bytes=0-3"})
    r_thumb = client.get("/api/vods/2026-11-10_http_stab/thumb")

    login = client.post("/api/admin", json={"login": "krafen", "password": "stab-pass-123"}, headers=hdrs)
    ov = client.post(
        "/api/admin/vods/override",
        json={"vod_id": "2026-11-10_http_stab", "custom_title": "HTTP Кастом", "custom_note": "Заметка", "hidden": False},
        headers=hdrs,
    )
    overview = client.get("/api/admin/overview?days=7")
    rst = client.post("/api/admin/vods/reset-thumb", json={"vod_id": "2026-11-10_http_stab"}, headers=hdrs)
    clr_th = client.post("/api/admin/cache/clear", json={"target": "thumbs"}, headers=hdrs)
    clr_ch = client.post("/api/admin/cache/clear", json={"target": "chats"}, headers=hdrs)

    # Backup / Restore сохраняет vod_overrides и не ломает danonsha
    bkp = client.get("/api/admin/backup")
    bkp_json = bkp.json()
    bkp_json["vod_overrides"]["2026-11-10_http_stab"]["custom_title"] = "После бэкапа"
    restored = client.post("/api/admin/restore", json=bkp_json, headers=hdrs)
    vods_after = client.get("/api/vods").json()["vods"]

    # Скрипт danonsha профиль не сбрасывает vod_overrides основного профиля
    dan_bkp = {"schema": "krafen-backup-v1", "collections": bkp_json["collections"], "vod_overrides": {"2026-11-10_http_stab": {"custom_title": "EVIL"}}}
    dan_status = server._backup_service.import_collections_backup(dan_bkp, "danonsha")[0]
    vods_final = client.get("/api/vods").json()["vods"]

print(json.dumps({
    "r_vods": r_vods.status_code,
    "r_stream": [r_stream.status_code, r_stream.content.decode()],
    "r_thumb": r_thumb.status_code,
    "login": login.status_code,
    "ov": ov.status_code,
    "thumb_stats": overview.json()["caches"]["vod_thumbs"],
    "chat_stats": overview.json()["caches"]["vod_chats"],
    "rst": rst.json(),
    "local_thumb_exists_after_rst": local_thumb.exists(),
    "clr_th": clr_th.json(),
    "clr_ch": clr_ch.json(),
    "restored": restored.status_code,
    "title_after_restore": [v["title"] for v in vods_after if v["id"] == "2026-11-10_http_stab"],
    "dan_status": dan_status,
    "title_after_dan": [v["title"] for v in vods_final if v["id"] == "2026-11-10_http_stab"],
}))
"""
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(out["r_vods"], 200)
            self.assertEqual(out["r_stream"], [206, "0123"])
            self.assertEqual(out["r_thumb"], 200)
            self.assertEqual(out["login"], 200)
            self.assertEqual(out["ov"], 200)
            self.assertGreaterEqual(out["thumb_stats"]["count"], 1)
            self.assertGreaterEqual(out["chat_stats"]["count"], 1)
            self.assertEqual(out["rst"]["removed"], 1)
            self.assertFalse(out["local_thumb_exists_after_rst"])
            self.assertEqual(out["clr_th"]["removed"], 1)
            self.assertEqual(out["clr_ch"]["removed"], 1)
            self.assertEqual(out["restored"], 200)
            self.assertEqual(out["title_after_restore"], ["После бэкапа"])
            self.assertEqual(out["dan_status"], 200)
            self.assertEqual(out["title_after_dan"], ["После бэкапа"])


if __name__ == "__main__":
    unittest.main()
