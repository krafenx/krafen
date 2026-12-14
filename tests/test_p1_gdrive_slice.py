"""Тесты P1 / Среза 5.3: Google Drive Integration, GDriveService, устойчивость к ошибкам и контракты."""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import load_settings
from krafen_app.core.notifications import NotificationService
from krafen_app.integrations.gdrive import (
    GDriveClient,
    GDriveError,
    GDriveHTTPError,
    GDriveInvalidResponseError,
    GDriveTimeoutError,
    parse_drive_filename,
    parse_drive_folder_name,
    parse_embedded_folder_html,
    sanitize_gdrive_id,
)
from krafen_app.repositories.db import db_lock
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.gdrive_service import GDriveService


class _FakeResp:
    def __init__(
        self,
        status_code: int = 200,
        *,
        text: str = "",
        json_data: Any = None,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status_code
        self.ok = 200 <= status_code < 400
        self.text = text
        self._json_data = json_data
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self._chunks = chunks if chunks is not None else [text.encode("utf-8")]

    def json(self) -> Any:
        return self._json_data

    def iter_content(self, chunk_size: int = 16384):
        del chunk_size
        for c in self._chunks:
            yield c

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler

    def get(self, url: str, **kwargs: Any) -> _FakeResp:
        return self._handler(url, kwargs)

    def close(self) -> None:
        pass


class P1GDriveSliceTests(unittest.TestCase):
    def _make_settings(self, tmp: Path, *, folder_id: str = "1RootFolderId123456", api_key: str = ""):
        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(tmp / "data"),
                "RECORD_DIR": str(tmp / "vods"),
                "GDRIVE_FOLDER_ID": folder_id,
                "GDRIVE_API_KEY": api_key,
            },
            clear=False,
        ):
            return load_settings(ROOT, tmp / ".env")

    def test_id_normalization_filename_and_embedded_html_parsing(self) -> None:
        self.assertEqual(sanitize_gdrive_id("1AbCdEfGhIjKlMnOpQrSt"), "1AbCdEfGhIjKlMnOpQrSt")
        self.assertEqual(
            sanitize_gdrive_id("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrSt?usp=sharing"),
            "1AbCdEfGhIjKlMnOpQrSt",
        )
        self.assertEqual(sanitize_gdrive_id("short"), "")

        p_file = parse_drive_filename("ремонт [2026-03-10_18-30] danonsha - Стрим на кухне.mp4", "fallback01")
        self.assertEqual(p_file["id"], "2026-03-10_18-30")
        self.assertEqual(p_file["note"], "ремонт")
        self.assertEqual(p_file["title"], "Стрим на кухне")

        p_fld = parse_drive_folder_name("2026-04-05_21-00_elden-ring", "fallback02")
        self.assertEqual(p_fld["id"], "2026-04-05_21-00_elden-ring")
        self.assertEqual(p_fld["sort_key"], "2026-04-05_21-00_elden-ring")

        sample_html = """
        <div class="flip-entries">
          <div class="flip-entry">
            <a href="https://drive.google.com/drive/folders/1SubFolderId0001"></a>
            <div class="flip-entry-title">2026-04-05_21-00_elden</div>
          </div>
          <div class="flip-entry">
            <a href="https://drive.google.com/file/d/1FlatVideoFile002/view"></a>
            <div class="flip-entry-title">2026-04-01_19-00-flat.mp4</div>
          </div>
        </div>
        """
        entries = parse_embedded_folder_html(sample_html)
        self.assertEqual(
            entries,
            [
                {"id": "1SubFolderId0001", "name": "2026-04-05_21-00_elden", "kind": "folder", "size": 0},
                {"id": "1FlatVideoFile002", "name": "2026-04-01_19-00-flat.mp4", "kind": "file", "size": 0},
            ],
        )

    def test_client_api_pagination_html_errors_timeouts_and_retries(self) -> None:
        # 1. Drive API v3 + пагинация nextPageToken
        api_calls: list[dict[str, Any]] = []

        def _api_get(url: str, **kwargs: Any) -> _FakeResp:
            api_calls.append(dict(kwargs.get("params") or {}))
            pt = (kwargs.get("params") or {}).get("pageToken", "")
            if not pt:
                return _FakeResp(
                    200,
                    json_data={
                        "files": [{"id": "1FldApi000001", "name": "2026-05-01_18-00", "mimeType": "application/vnd.google-apps.folder"}],
                        "nextPageToken": "p2",
                    },
                )
            return _FakeResp(
                200,
                json_data={
                    "files": [{"id": "1VidApi000002", "name": "2026-05-02_18-00.mp4", "mimeType": "video/mp4", "size": "2048"}],
                },
            )

        client = GDriveClient(api_key_provider=lambda: "secret_api_key_xyz", http_get=_api_get, retry_delay_s=0.0)
        res = client.list_folder("1RootFolderId123456")
        self.assertTrue(res.ok)
        self.assertTrue(res.used_api_key)
        self.assertEqual(len(res.entries), 2)
        self.assertEqual(res.entries[0]["kind"], "folder")
        self.assertEqual(res.entries[1]["size"], 2048)
        self.assertEqual(len(api_calls), 2)

        # 2. HTTP 403 / 404 без ретраев + контролируемое исключение
        for code, expected_kind in ((403, "forbidden"), (404, "not_found")):
            attempts = [0]

            def _err_get(url: str, c: int = code, **kwargs: Any) -> _FakeResp:
                attempts[0] += 1
                return _FakeResp(c, text="denied")

            c_err = GDriveClient(api_key_provider=lambda: "super_secret_key", http_get=_err_get, max_retries=1, retry_delay_s=0.0)
            with self.assertRaises(GDriveHTTPError) as ctx:
                c_err.fetch_folder_entries("1RootFolderId123456")
            self.assertEqual(ctx.exception.status_code, code)
            self.assertEqual(ctx.exception.kind, expected_kind)
            self.assertNotIn("super_secret_key", str(ctx.exception))
            self.assertEqual(attempts[0], 1)

            listing = c_err.list_folder("1RootFolderId123456")
            self.assertFalse(listing.ok)
            self.assertEqual(listing.error_kind, expected_kind)
            self.assertEqual(listing.status_code, code)

        # 3. HTTP 429 и таймауты -> повторная попытка и успех при восстановлении
        seq = [
            _FakeResp(429, text="rate limit"),
            _FakeResp(200, text='<div class="flip-entries"></div>'),
        ]
        c_retry_429 = GDriveClient(http_get=lambda u, **kw: seq.pop(0), max_retries=1, retry_delay_s=0.0)
        res_429 = c_retry_429.list_folder("1RootFolderId123456")
        self.assertTrue(res_429.ok)
        self.assertEqual(res_429.entries, [])

        # Постоянный 429 после исчерпания попыток -> контролируемая ошибка
        c_fail_429 = GDriveClient(http_get=lambda u, **kw: _FakeResp(429), max_retries=1, retry_delay_s=0.0)
        with self.assertRaises(GDriveHTTPError) as ctx429:
            c_fail_429.fetch_folder_entries("1RootFolderId123456")
        self.assertEqual(ctx429.exception.status_code, 429)

        # Таймаут -> повторная попытка -> успех, либо контролируемый GDriveTimeoutError
        timeout_calls = [0]

        def _timeout_then_ok(url: str, **kwargs: Any) -> _FakeResp:
            timeout_calls[0] += 1
            if timeout_calls[0] == 1:
                raise requests.Timeout("read timed out")
            return _FakeResp(200, text='<div class="flip-entries"></div>')

        c_to_ok = GDriveClient(http_get=_timeout_then_ok, max_retries=1, retry_delay_s=0.0)
        self.assertTrue(c_to_ok.list_folder("1RootFolderId123456").ok)

        def _always_timeout(url: str, **kwargs: Any) -> _FakeResp:
            raise requests.Timeout("still timed out")

        c_to_fail = GDriveClient(http_get=_always_timeout, max_retries=1, retry_delay_s=0.0)
        with self.assertRaises(GDriveTimeoutError):
            c_to_fail.fetch_folder_entries("1RootFolderId123456")
        self.assertEqual(c_to_fail.list_folder("1RootFolderId123456").error_kind, "timeout")

        # 4. Некорректный HTML без flip-entry -> invalid_response
        c_bad_html = GDriveClient(http_get=lambda u, **kw: _FakeResp(200, text="<html>Sign in</html>"), retry_delay_s=0.0)
        with self.assertRaises(GDriveInvalidResponseError):
            c_bad_html.fetch_folder_entries("1RootFolderId123456")

        # 5. Скачивание файла с подтверждением UUID и Range-проба размера
        def _dl_handler(url: str, kw: dict[str, Any]) -> _FakeResp:
            params = kw.get("params") or {}
            if (kw.get("headers") or {}).get("Range") == "bytes=0-0":
                return _FakeResp(206, headers={"Content-Range": "bytes 0-0/5368709120", "Content-Type": "video/mp4"})
            if "uuid" not in params:
                return _FakeResp(
                    200,
                    text='<form><input type="hidden" name="uuid" value="confUuid_12345"></form>',
                    headers={"Content-Type": "text/html"},
                )
            return _FakeResp(
                200,
                text='{"title":"Confirmed Stream"}',
                headers={"Content-Type": "application/json"},
            )

        c_dl = GDriveClient(session_factory=lambda: _FakeSession(_dl_handler))
        self.assertEqual(c_dl.probe_file_size("1VideoFileId00001"), 5368709120)
        raw_meta = c_dl.download_small_bytes("1MetaFileId000001")
        self.assertEqual(json.loads(raw_meta.decode("utf-8"))["title"], "Confirmed Stream")

    def test_sync_discovery_update_deletion_error_safety_overrides_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = self._make_settings(tmp_path)
            (tmp_path / "data").mkdir(parents=True, exist_ok=True)
            vod_repo = VodRepository(settings.db_path, lock=db_lock)
            vod_repo.init_schema_and_seed(gdrive_folder_id="")
            kv_repo = KVRepository(settings.auth_db_path, lock=db_lock)
            kv_repo.init_schema_and_migrate(settings.data_dir, now=1000)

            # Пользовательские overrides и исторический плоский VOD
            kv_repo.write_vod_overrides(
                {"2026-06-01_19-00_s1": {"custom_title": "Кастом 1", "custom_note": "заметка", "hidden": True}}
            )
            vod_repo.upsert(
                {
                    "id": "2025-01-01_10-00",
                    "drive_id": "1HistFlatDriveId00",
                    "title": "Historical Flat",
                    "size_label": "4.0 GB",
                    "note": "hist",
                    "sort_key": "2025-01-01_10-00",
                    "folder_drive_id": "",
                }
            )

            folders_state: dict[str, list[dict[str, Any]]] = {
                "1RootFolderId123456": [
                    {"id": "1SubFolderOne001", "name": "2026-06-01_19-00_s1", "kind": "folder", "size": 0},
                    {"id": "1SubFolderTwo002", "name": "2026-06-02_19-00_s2", "kind": "folder", "size": 0},
                ],
                "1SubFolderOne001": [
                    {"id": "1VidFileOne00001", "name": "video.mp4", "kind": "file", "size": 2147483648},
                    {"id": "1MetaFileOne0001", "name": "meta.json", "kind": "file", "size": 120},
                    {"id": "1ChatFileOne0001", "name": "chat.jsonl", "kind": "file", "size": 500},
                ],
                "1SubFolderTwo002": [
                    {"id": "1VidFileTwo00002", "name": "stream.mkv", "kind": "file", "size": 1073741824},
                    {"id": "1TrFileTwo000002", "name": "transcript.vtt", "kind": "file", "size": 300},
                ],
            }
            meta_title = ["Meta Title v1"]
            fail_mode = [False]
            alerts: list[str] = []

            class _FakeClient:
                def list_folder(self, folder_id: str):
                    from krafen_app.integrations.gdrive import GDriveFolderListing

                    if fail_mode[0]:
                        return GDriveFolderListing(ok=False, entries=[], error_kind="timeout")
                    return GDriveFolderListing(ok=True, entries=list(folders_state.get(folder_id, [])), used_api_key=True)

                def download_small_bytes(self, drive_id: str, max_bytes: int = 8 * 1024 * 1024):
                    del max_bytes
                    if drive_id == "1MetaFileOne0001":
                        return json.dumps({"title": meta_title[0], "game": "Deadlock", "duration_s": 3600}).encode("utf-8")
                    return None

                def probe_file_size(self, drive_id: str) -> int:
                    return 0

            notif = NotificationService(
                token_provider=lambda: "bot",
                chat_id_provider=lambda: "chat",
                sender=lambda t, c, m: (alerts.append(m) is None, "ok"),
            )
            svc = GDriveService(
                _FakeClient(),
                vod_repo,
                settings_provider=lambda: settings,
                notifications=notif,
            )

            # 1. Обнаружение новых VOD
            r1 = svc.sync_folder(force=False)
            self.assertEqual(r1.status, "ok")
            self.assertEqual(r1.upserted, 2)
            self.assertEqual(vod_repo.get_by_id("2026-06-01_19-00_s1")["title"], "Meta Title v1")
            self.assertEqual(vod_repo.get_by_id("2026-06-02_19-00_s2")["transcript_drive_id"], "1TrFileTwo000002")

            # 2. Временная ошибка (3 раза) -> записи НЕ удаляются + алерт отправлен на 3-й сбой
            fail_mode[0] = True
            for _ in range(3):
                r_err = svc.sync_folder(force=True)
                self.assertEqual(r_err.status, "upstream_error")
            self.assertEqual(len(alerts), 1)
            self.assertIsNotNone(vod_repo.get_by_id("2026-06-01_19-00_s1"))
            self.assertIsNotNone(vod_repo.get_by_id("2026-06-02_19-00_s2"))

            # 3. Восстановление + обновление существующего + удаление действительно пропавшей папки
            fail_mode[0] = False
            meta_title[0] = "Meta Title v2"
            folders_state["1RootFolderId123456"] = [
                {"id": "1SubFolderOne001", "name": "2026-06-01_19-00_s1", "kind": "folder", "size": 0},
            ]
            r2 = svc.sync_folder(force=True)
            self.assertEqual(r2.status, "ok")
            self.assertEqual(r2.deleted, 1)
            self.assertEqual(vod_repo.get_by_id("2026-06-01_19-00_s1")["title"], "Meta Title v2")
            self.assertIsNone(vod_repo.get_by_id("2026-06-02_19-00_s2"))

            # Историческая запись и пользовательские vod_overrides полностью сохранены
            self.assertIsNotNone(vod_repo.get_by_id("2025-01-01_10-00"))
            self.assertEqual(kv_repo.read_vod_overrides()["2026-06-01_19-00_s1"]["custom_title"], "Кастом 1")

            # 4. Конкурентный запуск синхронизации -> второй поток получает status="busy"
            entered = threading.Event()
            release = threading.Event()

            class _SlowClient(_FakeClient):
                def list_folder(self, folder_id: str):
                    if folder_id == "1RootFolderId123456":
                        entered.set()
                        release.wait(timeout=3.0)
                    return super().list_folder(folder_id)

            slow_svc = GDriveService(_SlowClient(), vod_repo, settings_provider=lambda: settings)
            box: list[str] = []
            t1 = threading.Thread(target=lambda: box.append(slow_svc.sync_folder(force=True).status))
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertEqual(slow_svc.sync_folder(force=True).status, "busy")
            release.set()
            t1.join(timeout=3.0)
            self.assertEqual(box, ["ok"])

            # 5. Rollback при ошибке apply_sync_batch не повреждает БД и освобождает блокировку
            class _BrokenSyncRepo:
                def list_folder_indexed(self):
                    return vod_repo.list_folder_indexed()

                def apply_sync_batch(self, prepared_rows, *, delete_ids=()):
                    raise RuntimeError("simulated sqlite failure")

            broken_svc = GDriveService(_FakeClient(), _BrokenSyncRepo(), settings_provider=lambda: settings)
            r_fail = broken_svc.sync_folder(force=True)
            self.assertEqual(r_fail.status, "error")
            self.assertFalse(broken_svc._worker_lock.locked())
            self.assertEqual(vod_repo.get_by_id("2026-06-01_19-00_s1")["title"], "Meta Title v2")

    def test_boundaries_no_sql_outside_repositories_and_no_cycles(self) -> None:
        sql_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )
        for rel_path in ("krafen_app/integrations/gdrive.py", "krafen_app/services/gdrive_service.py"):
            src = (ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(src)
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                    self.fail(f"DB call in {rel_path}: .{node.attr}()")
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_re.search(node.value):
                    self.fail(f"SQL literal in {rel_path}")
            self.assertNotIn("server", imports)
            self.assertNotIn("sqlite3", imports)
            for mod in imports:
                self.assertFalse(mod.startswith("fastapi"), f"{rel_path} must not import fastapi ({mod})")
                self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel_path} must not import routes ({mod})")

        srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("_parse_embedded_folder_html", srv_src.split("_parse_embedded_folder_html =")[1])
        self.assertNotIn("embeddedfolderview", srv_src)
        self.assertNotIn("googleapis.com/drive/v3/files", srv_src)

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

    def test_gdrive_http_contracts_preserved_via_server_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["VOD_ENABLED"] = "1"
            env["DATA_DIR"] = str(Path(tmp) / "data")
            env["RECORD_DIR"] = str(Path(tmp) / "vods")
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["TWITCH_PUSH_POLL"] = "0"
            env["GDRIVE_FOLDER_ID"] = "1MockRootFolder0001"
            env["IPINFO_TOKEN"] = ""
            env["TELEGRAM_BOT_TOKEN"] = ""
            env["ADMIN_PASSWORD"] = "gdrive-http-pass"

            script = """
import json
from fastapi.testclient import TestClient
from krafen_app.integrations.gdrive import GDriveFolderListing
import server

class _MockClient:
    def list_folder(self, folder_id: str) -> GDriveFolderListing:
        if folder_id == "1MockRootFolder0001":
            return GDriveFolderListing(
                ok=True,
                entries=[{"id": "1MockSub00001", "name": "2026-10-01_20-00_test", "kind": "folder", "size": 0}],
                used_api_key=False,
            )
        if folder_id == "1MockSub00001":
            return GDriveFolderListing(
                ok=True,
                entries=[{"id": "1MockVideo0001", "name": "video.mp4", "kind": "file", "size": 0}],
                used_api_key=False,
            )
        return GDriveFolderListing(ok=False, entries=[])

    def download_small_bytes(self, drive_id: str, max_bytes: int = 8 * 1024 * 1024):
        return None

    def probe_file_size(self, drive_id: str) -> int:
        return 3221225472

server._gdrive_service._client = _MockClient()

with TestClient(server.app, base_url="https://krafen.me") as client:
    headers = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}
    login = client.post("/api/admin", json={"login": "krafen", "password": "gdrive-http-pass"}, headers=headers)
    sync_resp = client.post("/api/admin/vods/sync", headers=headers)
    vods_resp = client.get("/api/vods")
    wrapped_resp = client.get("/api/wrapped")
    ov_resp = client.get("/api/admin/overview?days=14")

print(json.dumps({
    "login": login.status_code,
    "sync_status": sync_resp.status_code,
    "sync_body": sync_resp.json(),
    "vod_ids": [v["id"] for v in vods_resp.json()["vods"]],
    "vod_size": vods_resp.json()["vods"][0]["size_label"],
    "wrapped_status": wrapped_resp.status_code,
    "ov_status": ov_resp.status_code,
    "last_sync_ts": ov_resp.json()["vods"]["last_sync_ts"],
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
            self.assertEqual(out["sync_status"], 200)
            self.assertTrue(out["sync_body"]["ok"])
            self.assertEqual(out["sync_body"]["count"], 1)
            self.assertEqual(out["vod_ids"], ["2026-10-01_20-00_test"])
            self.assertEqual(out["vod_size"], "3.00 GB")
            self.assertEqual(out["wrapped_status"], 200)
            self.assertEqual(out["ov_status"], 200)
            self.assertGreater(out["last_sync_ts"], 0)


if __name__ == "__main__":
    unittest.main()
