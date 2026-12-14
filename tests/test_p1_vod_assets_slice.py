"""Тесты P1 / Среза 5.5: VodAssetsService, JSONL/WebVTT, Path Traversal, лимиты и контракты."""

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
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import MIME, load_settings
from krafen_app.repositories.db import db_lock
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.vod_assets_service import (
    VodAssetError,
    VodAssetsService,
    VodChatAsset,
    VodTranscriptAsset,
    _is_contained_regular_file,
    parse_chat_jsonl,
)
from krafen_app.services.vod_service import VodService, parse_vtt_seconds, parse_webvtt_cues


class P1VodAssetsSliceTests(unittest.TestCase):
    def _build_services(
        self,
        tmp: Path,
        *,
        drive_files: dict[str, bytes] | None = None,
        max_chat_bytes: int = 20 * 1024 * 1024,
        max_transcript_bytes: int = 10 * 1024 * 1024,
    ):
        data_dir = tmp / "data"
        record_dir = tmp / "vods"
        data_dir.mkdir(parents=True, exist_ok=True)
        record_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": str(data_dir), "RECORD_DIR": str(record_dir), "GDRIVE_FOLDER_ID": ""},
            clear=False,
        ):
            settings = load_settings(ROOT, tmp / ".env")

        vod_repo = VodRepository(settings.db_path, lock=db_lock)
        vod_repo.init_schema_and_seed(gdrive_folder_id="")
        kv_repo = KVRepository(settings.auth_db_path, lock=db_lock)
        kv_repo.init_schema_and_migrate(data_dir, now=1000)

        vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)
        files = drive_files if drive_files is not None else {}

        class _FakeGDriveAssets:
            def __init__(self) -> None:
                self.calls: list[tuple[str, int]] = []

            def download_small_bytes(self, drive_id: str, max_bytes: int = 8 * 1024 * 1024) -> bytes | None:
                self.calls.append((drive_id, max_bytes))
                blob = files.get(drive_id)
                if blob is None or len(blob) > max_bytes:
                    return None
                return blob

        gdrive_mock = _FakeGDriveAssets()
        assets_svc = VodAssetsService(
            vod_svc,
            gdrive_mock,
            settings_provider=lambda: settings,
            mime_map=MIME,
            max_chat_bytes=max_chat_bytes,
            max_transcript_bytes=max_transcript_bytes,
        )
        return vod_svc, assets_svc, gdrive_mock, settings, record_dir

    def test_jsonl_chat_parsing_normalization_corrupt_and_empty_inputs(self) -> None:
        self.assertEqual(parse_chat_jsonl(""), [])
        self.assertEqual(parse_chat_jsonl("   \n\n  "), [])

        raw_corrupt = "\n".join(
            [
                json.dumps({"offset_s": 12.345, "user": "alice", "msg": "Привет!", "color": "#ff0000"}),
                "{BROKEN JSON LINE",
                json.dumps([1, 2, 3]),
                json.dumps({"offset_s": "NaN", "author": "", "text": "Фолбек-сообщение"}),
                json.dumps({"t": -5, "name": "bob", "msg": "   "}),  # пустое сообщение отфильтровывается
                json.dumps({"timestamp_s": "inf", "user": "carol", "message": "Конечный тест"}),
            ]
        )
        msgs = parse_chat_jsonl(raw_corrupt)
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[0], {"offset_s": 12.35, "user": "alice", "msg": "Привет!", "color": "#ff0000"})
        self.assertEqual(msgs[1], {"offset_s": 0.0, "user": "аноним", "msg": "Фолбек-сообщение"})
        self.assertEqual(msgs[2], {"offset_s": 0.0, "user": "carol", "msg": "Конечный тест"})
        json.dumps(msgs)  # должен сериализоваться без NaN/Inf ошибок

    def test_webvtt_parsing_normalization_and_bad_timestamps(self) -> None:
        self.assertEqual(parse_vtt_seconds("NaN"), 0.0)
        self.assertEqual(parse_vtt_seconds("inf"), 0.0)
        self.assertEqual(parse_vtt_seconds("-12.5"), 0.0)
        self.assertEqual(parse_vtt_seconds("01:02:03,500"), 3723.5)

        vtt = (
            "WEBVTT\n\n"
            "00:00:01.000 --> 00:00:03.250 align:start\n"
            "Первая\n"
            "строка\n\n"
            "bad:ts --> -5.0\n"
            "Битая метка\n\n"
            "00:00:05.000 --> NaN\n\n"  # пустой текст пропускается
        )
        cues = parse_webvtt_cues(vtt)
        self.assertEqual(
            cues,
            [
                {"start": 1.0, "end": 3.25, "text": "Первая строка"},
                {"start": 0.0, "end": 0.0, "text": "Битая метка"},
            ],
        )
        json.dumps(cues)

    def test_service_local_remote_missing_traversal_and_size_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            remote_chat = (json.dumps({"offset_s": 5, "user": "u1", "msg": "из облака"}) + "\n").encode("utf-8")
            remote_vtt = "WEBVTT\n\n00:00:02.000 --> 00:00:04.000\nОблачные субтитры\n".encode("utf-8")

            vod_svc, assets_svc, gdrive_mock, settings, record_dir = self._build_services(
                tmp_path,
                drive_files={"drv_chat_1": remote_chat, "drv_vtt_1": remote_vtt},
                max_chat_bytes=2048,
                max_transcript_bytes=2048,
            )

            # 1. Path Traversal и недопустимые имена VOD
            for bad_id in ("../secret", "..\\win", "a/b", ".hidden", "trail.", "bad..id", "vod\x00id"):
                ch_err = assets_svc.get_chat_asset(bad_id)
                self.assertIsInstance(ch_err, VodAssetError, bad_id)
                self.assertEqual(ch_err.status_code, 404)
                tr_err = assets_svc.get_transcript_asset(bad_id)
                self.assertIsInstance(tr_err, VodAssetError, bad_id)
                self.assertEqual(tr_err.status_code, 404)

            # Прямая проверка удержания внутри разрешённой директории
            outside_secret = tmp_path / "outside.txt"
            outside_secret.write_text("SECRET", encoding="utf-8")
            self.assertFalse(_is_contained_regular_file(record_dir, outside_secret))
            self.assertFalse(_is_contained_regular_file(record_dir, record_dir / ".." / "outside.txt"))

            # Если ОС разрешает symlink (включая проверку при наличии прав), выход за record_dir блокируется
            sym_dir = record_dir / "2026-12-01_10-00"
            sym_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(outside_secret, sym_dir / "chat.jsonl")
                self.assertFalse(_is_contained_regular_file(record_dir, sym_dir / "chat.jsonl"))
                sym_res = assets_svc.get_chat_asset("2026-12-01_10-00")
                self.assertIsInstance(sym_res, VodAssetError)
                self.assertEqual(sym_res.status_code, 404)
            except (OSError, NotImplementedError):
                pass

            # 2. Локальные корректные chat.jsonl и transcript.vtt + пустые файлы
            loc = record_dir / "2026-12-02_18-00"
            loc.mkdir(parents=True, exist_ok=True)
            (loc / "chat.jsonl").write_text('{"offset_s": 1, "user": "k", "msg": "привет"}\n', encoding="utf-8")
            (loc / "transcript.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nЛокальный\n", encoding="utf-8")
            chat_loc = assets_svc.get_chat_asset("2026-12-02_18-00")
            self.assertIsInstance(chat_loc, VodChatAsset)
            self.assertEqual(len(assets_svc.read_chat_messages("2026-12-02_18-00")), 1)
            tr_loc = assets_svc.get_transcript_asset("2026-12-02_18-00")
            self.assertIsInstance(tr_loc, VodTranscriptAsset)
            self.assertEqual(tr_loc.cues, [{"start": 1.0, "end": 2.0, "text": "Локальный"}])

            empty_vod = record_dir / "2026-12-03_18-00"
            empty_vod.mkdir(parents=True, exist_ok=True)
            (empty_vod / "chat.jsonl").write_text("", encoding="utf-8")
            (empty_vod / "subtitles.vtt").write_text("", encoding="utf-8")
            self.assertEqual(assets_svc.read_chat_messages("2026-12-03_18-00"), [])
            tr_empty = assets_svc.get_transcript_asset("2026-12-03_18-00")
            self.assertIsInstance(tr_empty, VodTranscriptAsset)
            self.assertEqual(tr_empty.cues, [])

            # 3. Ограничение размера файлов -> 413
            big_vod = record_dir / "2026-12-04_18-00"
            big_vod.mkdir(parents=True, exist_ok=True)
            (big_vod / "chat.jsonl").write_bytes(b"a" * 3000)
            (big_vod / "transcript.vtt").write_bytes(b"b" * 3000)
            self.assertEqual(assets_svc.get_chat_asset("2026-12-04_18-00"), VodAssetError(413, "chat_too_large"))
            self.assertEqual(
                assets_svc.get_transcript_asset("2026-12-04_18-00"),
                VodAssetError(413, "transcript_too_large"),
            )

            # 4. Отсутствующие записи и загрузка + кэширование Drive чата/транскрипта
            self.assertEqual(assets_svc.get_chat_asset("no_such_vod"), VodAssetError(404, "no chat"))
            self.assertEqual(assets_svc.get_transcript_asset("no_such_vod"), VodTranscriptAsset(is_vtt=False, cues=[]))

            vod_svc.upsert_vod(
                {
                    "id": "2026-12-05_20-00",
                    "drive_id": "1DriveAssetTest001",
                    "title": "Drive Asset VOD",
                    "sort_key": "2026-12-05_20-00",
                    "chat_drive_id": "drv_chat_1",
                    "transcript_drive_id": "drv_vtt_1",
                }
            )
            ch_drv = assets_svc.get_chat_asset("2026-12-05_20-00")
            self.assertIsInstance(ch_drv, VodChatAsset)
            self.assertTrue((settings.chat_cache_dir / "2026-12-05_20-00.jsonl").is_file())
            self.assertEqual(len(gdrive_mock.calls), 1)
            # Повторный запрос берёт файл из кэша без повторного скачивания
            ch_cached = assets_svc.get_chat_asset("2026-12-05_20-00")
            self.assertIsInstance(ch_cached, VodChatAsset)
            self.assertEqual(len(gdrive_mock.calls), 1)

            tr_drv = assets_svc.get_transcript_asset("2026-12-05_20-00", output_format="json")
            self.assertEqual(tr_drv.cues, [{"start": 2.0, "end": 4.0, "text": "Облачные субтитры"}])
            self.assertTrue((settings.chat_cache_dir / "sub_2026-12-05_20-00.vtt").is_file())

    def test_boundaries_no_sql_outside_repositories_and_no_cycles(self) -> None:
        sql_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )
        src = (ROOT / "krafen_app" / "services" / "vod_assets_service.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
            if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                self.fail("Direct DB execution call in vod_assets_service.py")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_re.search(node.value):
                self.fail("SQL literal in vod_assets_service.py")
        self.assertNotIn("server", imports)
        self.assertNotIn("sqlite3", imports)
        for mod in imports:
            self.assertFalse(mod.startswith("fastapi"), f"vod_assets_service.py must not import fastapi ({mod})")
            self.assertFalse(mod.startswith("krafen_app.routes"), f"vod_assets_service.py must not import routes ({mod})")

        srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("def vod_chat(", srv_src)
        self.assertNotIn("def vod_transcript(", srv_src)

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

    def test_http_chat_and_transcript_contracts_via_server_app(self) -> None:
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
            env["ADMIN_PASSWORD"] = "assets-http-pass"

            vod_dir = record_dir / "2026-12-10_20-00"
            vod_dir.mkdir(parents=True, exist_ok=True)
            (vod_dir / "chat.jsonl").write_text(
                '{"offset_s": 2, "user": "viewer", "msg": "всем привет"}\n{broken\n',
                encoding="utf-8",
            )
            (vod_dir / "transcript.vtt").write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nСтрока 1\n",
                encoding="utf-8",
            )

            script = """
import json
from fastapi.testclient import TestClient
import server

with TestClient(server.app, base_url="https://krafen.me") as client:
    r_chat = client.get("/api/vods/2026-12-10_20-00/chat")
    r_chat_missing = client.get("/api/vods/missing_vod/chat")
    r_chat_bad = client.get("/api/vods/bad..id/chat")
    r_tr_json = client.get("/api/vods/2026-12-10_20-00/transcript")
    r_tr_vtt = client.get("/api/vods/2026-12-10_20-00/transcript?format=vtt")
    r_tr_missing = client.get("/api/vods/missing_vod/transcript")

print(json.dumps({
    "chat_status": r_chat.status_code,
    "chat_nosniff": r_chat.headers.get("x-content-type-options"),
    "chat_body": r_chat.text,
    "chat_missing_status": r_chat_missing.status_code,
    "chat_missing_err": r_chat_missing.json(),
    "chat_bad_status": r_chat_bad.status_code,
    "tr_json_status": r_tr_json.status_code,
    "tr_cues": r_tr_json.json()["cues"],
    "tr_vtt_status": r_tr_vtt.status_code,
    "tr_vtt_ctype": r_tr_vtt.headers.get("content-type"),
    "tr_vtt_text": r_tr_vtt.text,
    "tr_missing_status": r_tr_missing.status_code,
    "tr_missing_body": r_tr_missing.json(),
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
            self.assertEqual(out["chat_status"], 200)
            self.assertEqual(out["chat_nosniff"], "nosniff")
            self.assertIn("всем привет", out["chat_body"])
            self.assertEqual(out["chat_missing_status"], 404)
            self.assertEqual(out["chat_missing_err"], {"error": "no chat"})
            self.assertEqual(out["chat_bad_status"], 404)
            self.assertEqual(out["tr_json_status"], 200)
            self.assertEqual(out["tr_cues"], [{"start": 1.0, "end": 3.0, "text": "Строка 1"}])
            self.assertEqual(out["tr_vtt_status"], 200)
            self.assertIn("text/vtt", out["tr_vtt_ctype"])
            self.assertIn("WEBVTT", out["tr_vtt_text"])
            self.assertEqual(out["tr_missing_status"], 200)
            self.assertEqual(out["tr_missing_body"], {"cues": []})


if __name__ == "__main__":
    unittest.main()
