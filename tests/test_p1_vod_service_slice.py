"""Тесты P1 / Среза 5.2: VodService, метаданные, overrides, превью и HTTP-контракты."""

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
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import load_settings
from krafen_app.core.notifications import NotificationService
from krafen_app.repositories.analytics_repository import AnalyticsRepository
from krafen_app.repositories.db import analytics_db_lock, db_lock
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.analytics_service import AnalyticsService
from krafen_app.services.vod_service import VodService, parse_vod_chapters, parse_webvtt_cues


def _make_fake_jpeg(size: int = 1600) -> bytes:
    assert size >= 1024
    return b"\xff\xd8\xff\xe0" + (b"\x42" * (size - 6)) + b"\xff\xd9"


class P1VodServiceSliceTests(unittest.TestCase):
    def _build_env_and_service(
        self,
        tmp: Path,
        *,
        alerts: list[tuple[str, str]] | None = None,
    ) -> tuple[VodService, VodRepository, KVRepository, AnalyticsService, Path]:
        data_dir = tmp / "data"
        record_dir = tmp / "vods"
        data_dir.mkdir(parents=True, exist_ok=True)
        record_dir.mkdir(parents=True, exist_ok=True)

        with unittest.mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(data_dir),
                "RECORD_DIR": str(record_dir),
                "GDRIVE_FOLDER_ID": "",
                "TELEGRAM_BOT_TOKEN": "bot_tok",
                "TELEGRAM_ADMIN_CHAT_ID": "12345",
            },
            clear=False,
        ):
            settings = load_settings(ROOT, tmp / ".env")

        vod_repo = VodRepository(settings.db_path, lock=db_lock)
        vod_repo.init_schema_and_seed(gdrive_folder_id="")
        kv_repo = KVRepository(settings.auth_db_path, lock=db_lock)
        kv_repo.init_schema_and_migrate(data_dir, now=1000)

        ana_repo = AnalyticsRepository(settings.analytics_db_path, lock=analytics_db_lock)
        ana_repo.init_schema()
        ana_svc = AnalyticsService(
            ana_repo,
            geoip=None,  # type: ignore[arg-type]
            secret_key_provider=lambda: "secret-key-at-least-32-chars-long-ok",
            client_ip_fn=lambda _: "1.1.1.1",
            is_trusted_proxy_fn=lambda _: False,
            effective_host_fn=lambda _: "krafen.me",
            public_origin_provider=lambda: "https://krafen.me",
            safe_name_fn=lambda _: True,
        )

        sent_alerts = alerts if alerts is not None else []
        notif = NotificationService(
            token_provider=lambda: "bot_tok",
            chat_id_provider=lambda: "12345",
            sender=lambda tok, cid, msg: (sent_alerts.append((cid, msg)) is None, "ok"),
        )

        svc = VodService(
            vod_repo,
            kv_repo=kv_repo,
            settings_provider=lambda: settings,
            traffic_recorder=ana_svc.record_vod_stream_bytes,
            notifications=notif,
            now_fn=lambda: 2000.0,
        )
        return svc, vod_repo, kv_repo, ana_svc, record_dir

    def test_empty_catalog_missing_records_and_crud_coordination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, vod_repo, _, _, _ = self._build_env_and_service(Path(tmp))

            # Пустой каталог и отсутствующие записи
            self.assertEqual(svc.list_vods(), [])
            self.assertIsNone(svc.get_vod("missing_vod"))
            self.assertIsNone(svc.get_vod("../escape"))
            self.assertIsNone(svc.get_drive_vod("missing_vod"))
            self.assertIsNone(svc.resolve_drive_id("missing_vod"))
            self.assertFalse(svc.delete_vod("missing_vod"))
            self.assertFalse(svc.delete_vod("../evil"))

            # CRUD через VodService + координация VodRepository
            svc.upsert_vod(
                {
                    "id": "2026-04-10_19-00",
                    "drive_id": "1DriveIdCrudTest001",
                    "title": "Spring Stream",
                    "size_label": "3.1 ГБ",
                    "note": "исходная заметка",
                    "sort_key": "2026-04-10_19-00",
                    "folder_drive_id": "fld1",
                    "chat_drive_id": "chat1",
                    "thumb_drive_id": "th1",
                    "meta_drive_id": "",
                    "transcript_drive_id": "tr1",
                    "game": "Deadlock",
                    "duration_s": 5400,
                    "started_at": "2026-04-10T19:00:00Z",
                }
            )
            self.assertEqual(svc.resolve_drive_id("2026-04-10_19-00"), "1DriveIdCrudTest001")
            item = svc.get_vod("2026-04-10_19-00")
            self.assertIsNotNone(item)
            self.assertEqual(item["source"], "gdrive")
            self.assertTrue(item["has_chat"])
            self.assertTrue(item["has_transcript"])
            self.assertEqual(item["stream_url"], "/api/vods/2026-04-10_19-00/stream")
            self.assertEqual([x["id"] for x in svc.list_vods()], ["2026-04-10_19-00"])
            self.assertIsNotNone(vod_repo.get_by_id("2026-04-10_19-00"))

            self.assertTrue(svc.delete_vod("2026-04-10_19-00"))
            self.assertEqual(svc.list_vods(), [])

    def test_metadata_overrides_visibility_thumbs_and_ports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            alerts: list[tuple[str, str]] = []
            svc, _, kv_repo, ana_svc, record_dir = self._build_env_and_service(Path(tmp), alerts=alerts)

            # Локальный VOD с meta.json и главами
            local_dir = record_dir / "2026-05-05_20-00"
            local_dir.mkdir(parents=True, exist_ok=True)
            (local_dir / "video.mp4").write_bytes(b"video")
            (local_dir / "chat.jsonl").write_text("{}\n", encoding="utf-8")
            (local_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "title": "Local Meta Title",
                        "game": "Factorio",
                        "duration_s": 3600,
                        "note": "orig note",
                        "chapters": [{"t": 90, "title": "Base"}, {"t": "10", "label": "Start"}],
                    }
                ),
                encoding="utf-8",
            )
            # Drive VOD (старше по sort_key)
            svc.upsert_vod(
                {
                    "id": "2026-05-01_18-00",
                    "drive_id": "1DriveMetaOvTest002",
                    "title": "Drive Orig Title",
                    "size_label": "2.0 ГБ",
                    "note": "drive note",
                    "sort_key": "2026-05-01_18-00",
                }
            )

            chapters = parse_vod_chapters([{"t": 90, "title": "Base"}, {"t": "10", "label": "Start"}])
            self.assertEqual(chapters, [{"t": 10, "title": "Start"}, {"t": 90, "title": "Base"}])
            cues = parse_webvtt_cues("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nПервая фраза\n")
            self.assertEqual(cues, [{"start": 1.0, "end": 2.5, "text": "Первая фраза"}])

            listed = svc.list_vods()
            self.assertEqual([v["id"] for v in listed], ["2026-05-05_20-00", "2026-05-01_18-00"])
            self.assertEqual(listed[0]["chapters"], [{"t": 10, "title": "Start"}, {"t": 90, "title": "Base"}])

            # Overrides: изменение названия/описания и скрытие/показ
            st, _, _ = svc.update_vod_override_fields(
                "2026-05-01_18-00",
                custom_title="Новое название",
                custom_note="новое описание",
            )
            self.assertEqual(st, 200)
            st_vis, _, _ = svc.set_vod_visibility("2026-05-01_18-00", hidden=True)
            self.assertEqual(st_vis, 200)
            self.assertEqual(kv_repo.read_vod_overrides()["2026-05-01_18-00"]["custom_title"], "Новое название")

            self.assertEqual([v["id"] for v in svc.list_vods(include_hidden=False)], ["2026-05-05_20-00"])
            self.assertIsNone(svc.get_vod("2026-05-01_18-00", include_hidden=False))

            hidden_view = svc.get_vod("2026-05-01_18-00", include_hidden=True)
            self.assertIsNotNone(hidden_view)
            self.assertEqual(hidden_view["title"], "Новое название")
            self.assertEqual(hidden_view["orig_title"], "Drive Orig Title")
            self.assertTrue(hidden_view["hidden"])

            svc.set_vod_visibility("2026-05-01_18-00", hidden=False)
            self.assertEqual(len(svc.list_vods(include_hidden=False)), 2)

            svc.override_vod({"vod_id": "2026-05-01_18-00", "reset": True})
            self.assertEqual(svc.get_vod("2026-05-01_18-00")["title"], "Drive Orig Title")

            # Превью и thumbnail overrides
            self.assertEqual(svc.save_client_thumb("missing", _make_fake_jpeg())[0], 404)
            self.assertEqual(svc.save_client_thumb("2026-05-01_18-00", b"short")[0], 400)
            self.assertEqual(svc.save_client_thumb("2026-05-01_18-00", b"X" * 1500)[0], 400)

            jpeg_a = _make_fake_jpeg(1600)
            self.assertEqual(svc.save_client_thumb("2026-05-01_18-00", jpeg_a), (200, {"cached": True}))
            self.assertTrue(svc.has_cached_thumb("2026-05-01_18-00"))
            self.assertEqual(
                svc.save_client_thumb("2026-05-01_18-00", jpeg_a),
                (200, {"cached": True, "already": True}),
            )
            jpeg_b = _make_fake_jpeg(1800)
            self.assertEqual(
                svc.save_client_thumb("2026-05-01_18-00", jpeg_b, force_override=True),
                (200, {"cached": True}),
            )
            self.assertEqual(svc.resolve_thumb_cache_path("2026-05-01_18-00").read_bytes(), jpeg_b)

            rst_st, rst_body, _ = svc.reset_vod_thumbs("2026-05-01_18-00")
            self.assertEqual(rst_st, 200)
            self.assertEqual(rst_body["removed"], 1)
            self.assertFalse(svc.has_cached_thumb("2026-05-01_18-00"))

            # Analytics (VodTrafficRecorder) и Notifications
            svc.record_stream_traffic("2026-05-01_18-00", 4096)
            self.assertEqual(ana_svc.buf_vods["2026-05-01_18-00"][3], 4096)
            self.assertTrue(svc.notify_alert("vod_test", "VOD alert"))

    def test_boundaries_no_sql_outside_repositories_and_no_cycles(self) -> None:
        sql_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )
        vod_svc_src = (ROOT / "krafen_app" / "services" / "vod_service.py").read_text(encoding="utf-8")
        tree = ast.parse(vod_svc_src)
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
            if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                self.fail(f"Direct DB execution in vod_service.py: .{node.attr}()")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_re.search(node.value):
                self.fail("SQL literal found in vod_service.py")

        self.assertNotIn("server", imports)
        self.assertNotIn("sqlite3", imports)
        for mod in imports:
            self.assertFalse(mod.startswith("fastapi"), f"vod_service.py must not import fastapi ({mod})")
            self.assertFalse(mod.startswith("krafen_app.routes"), f"vod_service.py must not import routes ({mod})")

        # Проверяем, что AdminService делегирует override/thumb логику без дублирования
        admin_svc_src = (ROOT / "krafen_app" / "services" / "admin_service.py").read_text(encoding="utf-8")
        self.assertNotIn("write_vod_overrides", admin_svc_src)

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

    def test_vod_service_http_contracts_via_server_app(self) -> None:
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
            env["ADMIN_PASSWORD"] = "vod-svc-pass-123"

            local_vod = record_dir / "2026-09-02_20-00"
            local_vod.mkdir(parents=True, exist_ok=True)
            (local_vod / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
            (local_vod / "meta.json").write_text(json.dumps({"title": "HTTP Local VOD", "game": "CS2"}), encoding="utf-8")

            script = """
import json
from fastapi.testclient import TestClient
import server

fake_jpeg = b"\\xff\\xd8\\xff\\xe0" + (b"\\x42" * 1500) + b"\\xff\\xd9"
headers = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}

with TestClient(server.app, base_url="https://krafen.me") as client:
    server._vod_service.upsert_vod({
        "id": "2026-09-01_18-00",
        "drive_id": "1HttpDriveVod001",
        "title": "HTTP Drive VOD",
        "size_label": "3.0 ГБ",
        "note": "",
        "sort_key": "2026-09-01_18-00",
        "folder_drive_id": "",
        "chat_drive_id": "",
        "thumb_drive_id": "",
        "meta_drive_id": "",
        "transcript_drive_id": "",
        "game": "Dota 2",
        "duration_s": 3600,
        "started_at": "2026-09-01T18:00:00Z",
    })

    login = client.post("/api/admin", json={"login": "krafen", "password": "vod-svc-pass-123"}, headers=headers)
    ov_set = client.post(
        "/api/admin/vods/override",
        json={"vod_id": "2026-09-01_18-00", "custom_title": "Кастом HTTP", "hidden": True},
        headers=headers,
    )
    pub_hidden = client.get("/api/vods").json()["vods"]
    adm_ov = client.get("/api/admin/overview?days=14").json()["vods"]
    ov_show = client.post(
        "/api/admin/vods/override",
        json={"vod_id": "2026-09-01_18-00", "custom_title": "Кастом HTTP", "hidden": False},
        headers=headers,
    )
    pub_visible = client.get("/api/vods").json()["vods"]

    th_bad = client.post("/api/vods/2026-09-01_18-00/thumb", content=b"bad", headers=headers)
    th_ok = client.post("/api/vods/2026-09-01_18-00/thumb", content=fake_jpeg, headers=headers)
    th_already = client.post("/api/vods/2026-09-01_18-00/thumb", content=fake_jpeg, headers=headers)
    th_get = client.get("/api/vods/2026-09-01_18-00/thumb")
    th_reset = client.post("/api/admin/vods/reset-thumb", json={"vod_id": "2026-09-01_18-00"}, headers=headers)

print(json.dumps({
    "login": login.status_code,
    "ov_set": ov_set.status_code,
    "pub_hidden_ids": [v["id"] for v in pub_hidden],
    "adm_total": adm_ov["total"],
    "adm_hidden": adm_ov["hidden_count"],
    "ov_show": ov_show.status_code,
    "pub_visible": [(v["id"], v["title"]) for v in pub_visible],
    "th_bad": th_bad.status_code,
    "th_ok": th_ok.json(),
    "th_already": th_already.json(),
    "th_get_status": th_get.status_code,
    "th_get_ctype": th_get.headers.get("content-type"),
    "th_reset": th_reset.json(),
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
            self.assertEqual(out["login"], 200)
            self.assertEqual(out["ov_set"], 200)
            self.assertEqual(out["pub_hidden_ids"], ["2026-09-02_20-00"])
            self.assertEqual(out["adm_total"], 2)
            self.assertEqual(out["adm_hidden"], 1)
            self.assertEqual(out["ov_show"], 200)
            self.assertEqual(
                out["pub_visible"],
                [["2026-09-02_20-00", "HTTP Local VOD"], ["2026-09-01_18-00", "Кастом HTTP"]],
            )
            self.assertEqual(out["th_bad"], 400)
            self.assertEqual(out["th_ok"], {"cached": True})
            self.assertEqual(out["th_already"], {"cached": True, "already": True})
            self.assertEqual(out["th_get_status"], 200)
            self.assertEqual(out["th_get_ctype"], "image/jpeg")
            self.assertEqual(out["th_reset"], {"ok": True, "removed": 1})


if __name__ == "__main__":
    unittest.main()
