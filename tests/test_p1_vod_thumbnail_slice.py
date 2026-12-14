"""Тесты P1 Среза 5.6: безопасная интеграция FFmpeg, VodThumbnailService и HTTP-маршруты миниатюр."""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from krafen_app.config import MIME, load_settings
from krafen_app.core.cache import ApiCache
from krafen_app.integrations.ffmpeg import (
    DEFAULT_MAX_THUMB_BYTES,
    FFmpegClient,
    MAX_STDERR_DIAG_CHARS,
    find_ffmpeg_binary,
    is_valid_jpeg_file,
    sanitize_ffmpeg_log,
)
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.vod_service import VodService
from krafen_app.services.vod_thumbnail_service import (
    VodThumbError,
    VodThumbFile,
    VodThumbnailService,
)

ROOT = Path(__file__).resolve().parent.parent


def _make_fake_jpeg(size: int = 1600, tag: bytes = b"JFIF") -> bytes:
    pad = max(1, size - 10)
    return b"\xff\xd8\xff\xe0" + tag[:4].ljust(4, b"0") + (b"\x42" * pad) + b"\xff\xd9"


class _FakePopenProcess:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        timeout: bool = False,
        on_communicate: Any = None,
    ) -> None:
        self.returncode: int | None = returncode
        self._stderr = stderr
        self._timeout = timeout
        self._on_communicate = on_communicate
        self.killed = False
        self.waited = False
        self.communicated_timeout: float | None = None

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        if self.killed:
            return b"", self._stderr
        self.communicated_timeout = timeout
        if self._on_communicate is not None:
            self._on_communicate()
        if self._timeout:
            self.returncode = None
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout or 1.0)
        return b"", self._stderr

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return -9 if self.killed else int(self.returncode or 0)


class _StubGDriveClient:
    def __init__(
        self,
        *,
        unreachable: bool = False,
        small_bytes_by_id: dict[str, bytes] | None = None,
        direct_url: str | None = None,
        fallback_image: bytes | None = None,
    ) -> None:
        self.unreachable = unreachable
        self.small_bytes_by_id = dict(small_bytes_by_id or {})
        self.direct_url = direct_url
        self.fallback_image = fallback_image
        self.direct_calls: list[str] = []
        self.fallback_calls: list[tuple[str, str]] = []

    def is_unreachable(self) -> bool:
        return self.unreachable

    def download_small_bytes(self, drive_id: str, max_bytes: int = 4 * 1024 * 1024) -> bytes | None:
        data = self.small_bytes_by_id.get(drive_id)
        if data is None or len(data) > max_bytes:
            return None
        return data

    def resolve_direct_url(self, drive_id: str) -> str | None:
        self.direct_calls.append(drive_id)
        return self.direct_url

    def fetch_thumbnail_image(
        self,
        drive_id: str,
        *,
        thumb_drive_id: str = "",
        max_bytes: int = 4 * 1024 * 1024,
    ) -> bytes | None:
        self.fallback_calls.append((drive_id, thumb_drive_id))
        if self.fallback_image is None or len(self.fallback_image) > max_bytes:
            return None
        return self.fallback_image


class P1VodThumbnailSliceTests(unittest.TestCase):
    def _build_env(self, tmp: str) -> tuple[Any, VodService, VodRepository, KVRepository]:
        root = Path(tmp)
        data_dir = root / "data"
        rec_dir = root / "vods"
        data_dir.mkdir(parents=True, exist_ok=True)
        rec_dir.mkdir(parents=True, exist_ok=True)

        settings = load_settings(ROOT)
        settings = type(settings)(
            **{
                **settings.__dict__,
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
        kv_repo = KVRepository(lambda: settings.auth_db_path)
        kv_repo.init_schema_and_migrate(data_dir, now=1_700_000_000)
        vod_repo = VodRepository(lambda: settings.db_path)
        vod_repo.init_schema_and_seed(gdrive_folder_id="")
        vod_svc = VodService(vod_repo, kv_repo=kv_repo, settings_provider=lambda: settings)
        return settings, vod_svc, vod_repo, kv_repo

    def test_ffmpeg_client_success_errors_timeout_corrupt_sanitization_and_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            video = tpath / "video.mp4"
            video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 128)
            dest = tpath / "thumb.jpg"

            # 1) Отсутствующий FFmpeg (и which -> None, и FileNotFoundError)
            missing_client = FFmpegClient(which_fn=lambda _: None)
            self.assertFalse(missing_client.is_available())
            res_missing = missing_client.extract_frame(str(video), dest, [5])
            self.assertFalse(res_missing.ok)
            self.assertTrue(res_missing.missing_binary)
            self.assertFalse(dest.exists())

            fnf_client = FFmpegClient(
                which_fn=lambda _: "mock-ffmpeg",
                popen_factory=lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("no binary")),
            )
            res_fnf = fnf_client.extract_frame(str(video), dest, [5])
            self.assertTrue(res_fnf.missing_binary)

            # 2) Небезопасные входные параметры отклоняются до запуска subprocess
            called = []
            guard_client = FFmpegClient(
                which_fn=lambda _: "mock-ffmpeg",
                popen_factory=lambda cmd, **kw: called.append(cmd) or _FakePopenProcess(),
            )
            self.assertEqual(guard_client.extract_frame("-vf=evil", dest, [1]).error, "invalid_input_target")
            self.assertEqual(
                guard_client.extract_frame("concat:/etc/passwd", dest, [1]).error, "invalid_input_target"
            )
            self.assertEqual(
                guard_client.extract_frame("http://insecure.example/v.mp4", dest, [1]).error,
                "invalid_input_target",
            )
            self.assertEqual(guard_client.extract_frame(str(tpath / "missing.mp4"), dest, [1]).error, "invalid_input_target")
            self.assertEqual(called, [])

            # 3) Успешная генерация: shell=False, args list, атомарная запись, нет .tmp остатков
            good_jpeg = _make_fake_jpeg(1800, b"GOOD")
            recorded_cmds: list[tuple[list[str], dict[str, Any]]] = []

            def good_popen(cmd: list[str], **kw: Any) -> _FakePopenProcess:
                recorded_cmds.append((cmd, kw))
                out_path = Path(cmd[-1])

                def _write() -> None:
                    out_path.write_bytes(good_jpeg)

                return _FakePopenProcess(returncode=0, on_communicate=_write)

            ok_client = FFmpegClient(which_fn=lambda _: "mock-ffmpeg", popen_factory=good_popen)
            res_ok = ok_client.extract_frame(str(video), dest, [15, 3])
            self.assertTrue(res_ok.ok)
            self.assertEqual(res_ok.returncode, 0)
            self.assertEqual(dest.read_bytes(), good_jpeg)
            self.assertTrue(is_valid_jpeg_file(dest))
            self.assertFalse(recorded_cmds[0][1]["shell"])
            self.assertIsInstance(recorded_cmds[0][0], list)
            self.assertIn("scale=960:-2", recorded_cmds[0][0])
            self.assertEqual(list(tpath.glob(".*.jpg")), [])

            # 4) Сохранение ранее существовавшей миниатюры при timeout / non-zero exit / corrupt output
            old_jpeg = dest.read_bytes()
            procs_created: list[_FakePopenProcess] = []

            def timeout_popen(cmd: list[str], **kw: Any) -> _FakePopenProcess:
                out_path = Path(cmd[-1])
                p = _FakePopenProcess(
                    timeout=True,
                    stderr=b"C:\\secret\\path\\file.mp4 https://drive.example/x?uuid=secret123 timeout",
                    on_communicate=lambda: out_path.write_bytes(b"partial-garbage"),
                )
                procs_created.append(p)
                return p

            to_client = FFmpegClient(which_fn=lambda _: "mock-ffmpeg", popen_factory=timeout_popen)
            res_to = to_client.extract_frame(str(video), dest, [10], timeout_s=2.0)
            self.assertFalse(res_to.ok)
            self.assertTrue(res_to.timed_out)
            self.assertTrue(procs_created[0].killed)
            self.assertEqual(dest.read_bytes(), old_jpeg)
            self.assertEqual(list(tpath.glob(".*.jpg")), [])
            self.assertNotIn("secret123", res_to.stderr_excerpt)
            self.assertNotIn("C:\\secret", res_to.stderr_excerpt)

            # Ненулевой код возврата + обрезка длинного stderr
            huge_stderr = (b"ERR secret_token=abc999 C:\\Users\\bob\\vod.mp4 " + b"X" * 2000)

            def fail_popen(cmd: list[str], **kw: Any) -> _FakePopenProcess:
                return _FakePopenProcess(returncode=1, stderr=huge_stderr)

            fail_client = FFmpegClient(which_fn=lambda _: "mock-ffmpeg", popen_factory=fail_popen)
            res_fail = fail_client.extract_frame(str(video), dest, [5])
            self.assertFalse(res_fail.ok)
            self.assertEqual(res_fail.returncode, 1)
            self.assertEqual(res_fail.error, "ffmpeg_nonzero_exit")
            self.assertLessEqual(len(res_fail.stderr_excerpt), MAX_STDERR_DIAG_CHARS)
            self.assertNotIn("abc999", res_fail.stderr_excerpt)
            self.assertNotIn("C:\\Users\\bob", res_fail.stderr_excerpt)
            self.assertEqual(dest.read_bytes(), old_jpeg)

            # Повреждённый выходной файл (не JPEG / обрезан) и переполнение лимита размера
            def corrupt_popen(cmd: list[str], **kw: Any) -> _FakePopenProcess:
                out_path = Path(cmd[-1])
                return _FakePopenProcess(
                    returncode=0,
                    on_communicate=lambda: out_path.write_bytes(b"NOT_A_JPEG" * 300),
                )

            corrupt_client = FFmpegClient(which_fn=lambda _: "mock-ffmpeg", popen_factory=corrupt_popen)
            res_corrupt = corrupt_client.extract_frame(str(video), dest, [5])
            self.assertFalse(res_corrupt.ok)
            self.assertEqual(res_corrupt.error, "corrupt_output")
            self.assertEqual(dest.read_bytes(), old_jpeg)
            self.assertEqual(list(tpath.glob(".*.jpg")), [])

            sanitized = sanitize_ffmpeg_log("token=xyz /var/data/private.mp4 https://x.test/a?k=1")
            self.assertNotIn("xyz", sanitized)
            self.assertNotIn("/var/data", sanitized)
            self.assertNotIn("https://x.test", sanitized)

    def test_real_ffmpeg_generation_when_installed(self) -> None:
        ffmpeg_exe = find_ffmpeg_binary(ROOT)
        if not ffmpeg_exe:
            self.skipTest("FFmpeg is not installed on host")
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            sample_mp4 = tpath / "sample.mp4"
            thumb_jpg = tpath / "thumb.jpg"
            gen = subprocess.run(
                [
                    ffmpeg_exe,
                    "-nostdin",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x240:rate=2:duration=2",
                    "-pix_fmt",
                    "yuv420p",
                    str(sample_mp4),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr.decode("utf-8", errors="replace"))
            client = FFmpegClient(root_dir=ROOT)
            res = client.extract_frame(str(sample_mp4), thumb_jpg, [1, 0])
            self.assertTrue(res.ok, res)
            self.assertTrue(is_valid_jpeg_file(thumb_jpg))
            self.assertLessEqual(thumb_jpg.stat().st_size, DEFAULT_MAX_THUMB_BYTES)

    def test_service_concurrency_traversal_symlinks_overrides_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, vod_svc, _, _ = self._build_env(tmp)
            cache = ApiCache()
            cache.set("vods", 60.0, 200, {"vods": []})
            invalidations: list[str] = []

            def _inv(prefix: str = "") -> int:
                invalidations.append(prefix)
                return cache.invalidate(prefix)

            # Локальный VOD с видео и длительностью
            vod_dir = settings.record_dir / "2026-10-01_19-00"
            vod_dir.mkdir(parents=True, exist_ok=True)
            (vod_dir / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 256)
            (vod_dir / "meta.json").write_text(
                json.dumps({"title": "Concurrent VOD", "duration_s": 600}),
                encoding="utf-8",
            )

            # Гонка конкурентных запросов: FFmpeg вызывается ровно 1 раз!
            call_counter = {"n": 0}
            count_lock = threading.Lock()
            gen_jpeg = _make_fake_jpeg(2048, b"RACE")

            def slow_mock_popen(cmd: list[str], **kw: Any) -> _FakePopenProcess:
                with count_lock:
                    call_counter["n"] += 1
                out_path = Path(cmd[-1])

                def _slow_write() -> None:
                    time.sleep(0.08)
                    out_path.write_bytes(gen_jpeg)

                return _FakePopenProcess(returncode=0, on_communicate=_slow_write)

            ffmpeg_client = FFmpegClient(which_fn=lambda _: "mock-ffmpeg", popen_factory=slow_mock_popen)
            gdrive_stub = _StubGDriveClient(
                direct_url="https://drive.usercontent.google.com/download?id=1DriveThumbVod&export=download",
                fallback_image=_make_fake_jpeg(1700, b"FBAK"),
            )
            thumb_svc = VodThumbnailService(
                vod_svc,
                ffmpeg_client,
                gdrive_stub,
                settings_provider=lambda: settings,
                mime_map=MIME,
                invalidate_cache_fn=_inv,
            )

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: thumb_svc.get_thumbnail("2026-10-01_19-00"), range(6)))

            self.assertEqual(call_counter["n"], 1)
            for item in results:
                self.assertIsInstance(item, VodThumbFile)
                self.assertEqual(item.file_path.read_bytes(), gen_jpeg)

            # Пользовательская обложка thumb_file в meta.json имеет приоритет
            custom_dir = settings.record_dir / "2026-10-02_19-00"
            custom_dir.mkdir(parents=True, exist_ok=True)
            custom_png = b"\x89PNG\r\n\x1a\n" + (b"\x11" * 900)
            (custom_dir / "custom_cover.png").write_bytes(custom_png)
            (custom_dir / "meta.json").write_text(
                json.dumps({"title": "Cover Override VOD", "thumb_file": "custom_cover.png"}),
                encoding="utf-8",
            )
            cover_res = thumb_svc.get_thumbnail("2026-10-02_19-00")
            self.assertIsInstance(cover_res, VodThumbFile)
            self.assertEqual(cover_res.media_type, "image/png")
            self.assertEqual(cover_res.file_path.name, "custom_cover.png")

            # Path traversal и отсутствующий VOD
            self.assertEqual(thumb_svc.get_thumbnail("../etc/passwd"), VodThumbError(404, "not found"))
            self.assertEqual(thumb_svc.get_thumbnail("missing-vod-999"), VodThumbError(404, "not found"))

            # Symlink escape защита (если ОС разрешает symlinks без admin-прав)
            outside_file = Path(tmp) / "outside_secret.mp4"
            outside_file.write_bytes(b"SECRET_VIDEO")
            sym_vod = settings.record_dir / "2026-10-03_symlink"
            sym_vod.mkdir(parents=True, exist_ok=True)
            (sym_vod / "meta.json").write_text(json.dumps({"title": "Symlink Test"}), encoding="utf-8")
            try:
                os.symlink(outside_file, sym_vod / "video.mp4")
                sym_created = True
            except (OSError, NotImplementedError):
                sym_created = False
            if sym_created:
                sym_res = thumb_svc.get_thumbnail("2026-10-03_symlink")
                self.assertIsInstance(sym_res, VodThumbError)
                self.assertEqual(sym_res.status_code, 404)

            # Drive VOD + upload override + reset + cache invalidation
            vod_svc.upsert_vod(
                {
                    "id": "2026-10-04_drive",
                    "drive_id": "1DriveThumbVod01",
                    "title": "Drive Thumb VOD",
                    "size_label": "1.0 ГБ",
                    "note": "",
                    "sort_key": "2026-10-04_drive",
                    "folder_drive_id": "",
                    "chat_drive_id": "",
                    "thumb_drive_id": "1ThumbFileDrive01",
                    "meta_drive_id": "",
                    "transcript_drive_id": "",
                    "game": "Dota 2",
                    "duration_s": 1200,
                    "started_at": "2026-10-04T18:00:00Z",
                }
            )
            drive_thumb = _make_fake_jpeg(1900, b"DRIV")
            gdrive_stub.small_bytes_by_id["1ThumbFileDrive01"] = drive_thumb
            dr_res = thumb_svc.get_thumbnail("2026-10-04_drive")
            self.assertIsInstance(dr_res, VodThumbFile)
            self.assertEqual(dr_res.file_path.read_bytes(), drive_thumb)

            # Ручной upload override + инвалидация API-кэша
            override_jpg = _make_fake_jpeg(2200, b"OVRD")
            st_ov, body_ov = thumb_svc.save_uploaded_thumbnail(
                "2026-10-04_drive", override_jpg, force_override=True
            )
            self.assertEqual((st_ov, body_ov), (200, {"cached": True}))
            self.assertEqual(dr_res.file_path.read_bytes(), override_jpg)
            self.assertIn("vods", invalidations)

            # Reset + regenerate
            cache.set("vods", 60.0, 200, {"vods": []})
            rst_st, rst_body, _ = thumb_svc.reset_thumbnail("2026-10-04_drive", regenerate=True)
            self.assertEqual(rst_st, 200)
            self.assertEqual(rst_body["removed"], 1)
            self.assertTrue(rst_body.get("regenerated"))
            self.assertIsNone(cache.get("vods"))

            # Некорректный vod_id при сбросе
            bad_rst, _, _ = thumb_svc.reset_thumbnail("../bad")
            self.assertEqual(bad_rst, 400)

    def test_boundaries_no_sql_outside_repositories_and_no_cycles(self) -> None:
        sql_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )
        checked_paths = [
            ROOT / "krafen_app" / "integrations" / "ffmpeg.py",
            ROOT / "krafen_app" / "services" / "vod_thumbnail_service.py",
            ROOT / "krafen_app" / "routes" / "vods.py",
        ]
        for path in checked_paths:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src)
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                    self.fail(f"Direct DB execution in {path.name}: .{node.attr}()")
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_re.search(node.value):
                    self.fail(f"SQL literal found in {path.name}")
                if path.name == "ffmpeg.py" and isinstance(node, ast.keyword) and node.arg == "shell":
                    if isinstance(node.value, ast.Constant) and node.value.value is True:
                        self.fail("shell=True must never be used in ffmpeg.py")
            self.assertNotIn("server", imports)
            self.assertNotIn("sqlite3", imports)
            if path.name != "vods.py":
                self.assertFalse(any(m.startswith("fastapi") for m in imports), f"{path.name} imports fastapi")

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

    def test_http_thumbnail_contracts_and_reset_via_server_app(self) -> None:
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            record_dir = tmp_path / "vods"
            local_vod = record_dir / "2026-10-10_thumb"
            local_vod.mkdir(parents=True, exist_ok=True)
            (local_vod / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 128)
            cover = _make_fake_jpeg(1600, b"HTTP")
            (local_vod / "custom_poster.jpg").write_bytes(cover)
            (local_vod / "meta.json").write_text(
                json.dumps({"title": "HTTP Thumb Local", "thumb_file": "custom_poster.jpg"}),
                encoding="utf-8",
            )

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
            env["ADMIN_PASSWORD"] = "thumb-pass-123"

            script = """
import json
from fastapi.testclient import TestClient
import server

cover = server._vod_service.find_local_vod("2026-10-10_thumb").joinpath("custom_poster.jpg").read_bytes()
upload_jpg_a = b"\\xff\\xd8\\xff\\xe0UPLA" + (b"\\x42" * 1690) + b"\\xff\\xd9"
upload_jpg_b = b"\\xff\\xd8\\xff\\xe0UPLB" + (b"\\x42" * 1890) + b"\\xff\\xd9"
headers = {"Origin": "https://krafen.me", "Sec-Fetch-Site": "same-origin"}

with TestClient(server.app, base_url="https://krafen.me") as client:
    r_local = client.get("/api/vods/2026-10-10_thumb/thumb")
    r_missing = client.get("/api/vods/nonexistent-vod/thumb")
    r_trav = client.get("/api/vods/..bad/thumb")

    server._vod_service.upsert_vod({
        "id": "2026-10-11_drive_http",
        "drive_id": "1DriveHttpThumb01",
        "title": "Drive HTTP Thumb",
        "size_label": "1.2 ГБ",
        "note": "",
        "sort_key": "2026-10-11_drive_http",
        "folder_drive_id": "",
        "chat_drive_id": "",
        "thumb_drive_id": "",
        "meta_drive_id": "",
        "transcript_drive_id": "",
        "game": "CS2",
        "duration_s": 900,
        "started_at": "2026-10-11T18:00:00Z",
    })

    unauth_up = client.post("/api/vods/2026-10-11_drive_http/thumb", content=upload_jpg_a, headers=headers)
    login = client.post("/api/admin", json={"login": "krafen", "password": "thumb-pass-123"}, headers=headers)
    up_a = client.post("/api/vods/2026-10-11_drive_http/thumb", content=upload_jpg_a, headers=headers)
    get_a = client.get("/api/vods/2026-10-11_drive_http/thumb")
    up_already = client.post("/api/vods/2026-10-11_drive_http/thumb", content=upload_jpg_b, headers=headers)
    up_force = client.post("/api/vods/2026-10-11_drive_http/thumb?force=1", content=upload_jpg_b, headers=headers)
    get_b = client.get("/api/vods/2026-10-11_drive_http/thumb")
    rst = client.post("/api/admin/vods/reset-thumb", json={"vod_id": "2026-10-11_drive_http"}, headers=headers)

print(json.dumps({
    "r_local_status": r_local.status_code,
    "r_local_match": r_local.content == cover,
    "r_local_cc": r_local.headers.get("cache-control", ""),
    "r_missing": r_missing.status_code,
    "r_trav": r_trav.status_code,
    "unauth_up": unauth_up.status_code,
    "login": login.status_code,
    "up_a": [up_a.status_code, up_a.json()],
    "get_a_status": get_a.status_code,
    "get_a_match": get_a.content == upload_jpg_a,
    "up_already": up_already.json(),
    "up_force": [up_force.status_code, up_force.json()],
    "get_b_match": get_b.content == upload_jpg_b,
    "rst": [rst.status_code, rst.json()],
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
            self.assertEqual(out["r_local_status"], 200)
            self.assertTrue(out["r_local_match"])
            self.assertIn("max-age=86400", out["r_local_cc"])
            self.assertEqual(out["r_missing"], 404)
            self.assertEqual(out["r_trav"], 404)
            self.assertIn(out["unauth_up"], (401, 403))
            self.assertEqual(out["login"], 200)
            self.assertEqual(out["up_a"], [200, {"cached": True}])
            self.assertEqual(out["get_a_status"], 200)
            self.assertTrue(out["get_a_match"])
            self.assertEqual(out["up_already"], {"cached": True, "already": True})
            self.assertEqual(out["up_force"], [200, {"cached": True}])
            self.assertTrue(out["get_b_match"])
            self.assertEqual(out["rst"][0], 200)
            self.assertEqual(out["rst"][1]["removed"], 1)


if __name__ == "__main__":
    unittest.main()
