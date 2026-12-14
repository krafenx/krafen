"""Тесты P1 / Среза 5.4: VodStreamService, HTTP Range (200/206/416), upstream Google Drive и маршруты."""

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

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from krafen_app.config import MIME, load_settings
from krafen_app.integrations.gdrive import GDriveClient
from krafen_app.repositories.db import db_lock
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.vod_repository import VodRepository
from krafen_app.services.vod_service import VodService
from krafen_app.services.vod_stream_service import VodStreamError, VodStreamPlan, VodStreamService


class _FakeStreamResp:
    def __init__(
        self,
        status_code: int = 200,
        *,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        raise_during_iter: BaseException | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self._chunks = chunks if chunks is not None else [b""]
        self._raise_during_iter = raise_during_iter
        self.closed = False

    def iter_content(self, chunk_size: int = 16384):
        del chunk_size
        for c in self._chunks:
            yield c
        if self._raise_during_iter is not None:
            raise self._raise_during_iter

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class _TrackingSession:
    def __init__(self, handler, tracker: list[dict[str, Any]]) -> None:
        self._handler = handler
        self._tracker = tracker
        self.closed = False
        self.responses: list[_FakeStreamResp] = []
        self.record = {"session": self, "requests": []}
        tracker.append(self.record)

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeStreamResp:
        self.record["requests"].append({"method": method, "url": url, "params": dict(kwargs.get("params") or {}), "headers": dict(kwargs.get("headers") or {})})
        resp = self._handler(method, url, kwargs)
        if isinstance(resp, BaseException):
            raise resp
        self.responses.append(resp)
        return resp

    def get(self, url: str, **kwargs: Any) -> _FakeStreamResp:
        return self.request("GET", url, **kwargs)

    def close(self) -> None:
        self.closed = True


class P1VodStreamSliceTests(unittest.TestCase):
    def _build_services(self, tmp: Path, *, session_handler=None, tracker=None):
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
        tracked_sessions = tracker if tracker is not None else []
        gdrive = GDriveClient(
            session_factory=(lambda: _TrackingSession(session_handler, tracked_sessions)) if session_handler else None,
        )
        traffic: list[tuple[str, int]] = []
        stream_svc = VodStreamService(
            vod_svc,
            gdrive,
            traffic_recorder=lambda vid, b: traffic.append((vid, b)),
            mime_map=MIME,
            chunk_size=4096,
        )
        return vod_svc, stream_svc, gdrive, traffic, record_dir, tracked_sessions

    def test_local_streaming_get_head_ranges_seeking_and_traffic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, stream_svc, _, traffic, record_dir, _ = self._build_services(Path(tmp))
            local_vod = record_dir / "2026-11-01_20-00"
            local_vod.mkdir(parents=True, exist_ok=True)
            payload = bytes(i % 251 for i in range(10000))
            (local_vod / "custom.mp4").write_bytes(payload)
            (local_vod / "meta.json").write_text(json.dumps({"video_file": "custom.mp4"}), encoding="utf-8")

            # Отсутствующий VOD
            missing = stream_svc.open_vod_stream("no_such_vod")
            self.assertIsInstance(missing, VodStreamError)
            self.assertEqual(missing.status_code, 404)

            # GET без Range -> 200 полный файл блоками
            full_plan = stream_svc.open_vod_stream("2026-11-01_20-00", method="GET")
            self.assertIsInstance(full_plan, VodStreamPlan)
            self.assertEqual(full_plan.status_code, 200)
            self.assertEqual(full_plan.headers["Accept-Ranges"], "bytes")
            self.assertEqual(full_plan.headers["Content-Length"], "10000")
            self.assertNotIn("Content-Range", full_plan.headers)
            chunks = list(full_plan.chunks_factory())
            self.assertGreater(len(chunks), 1)
            self.assertEqual(b"".join(chunks), payload)
            self.assertEqual(traffic[-1], ("2026-11-01_20-00", 10000))

            # HEAD без Range -> 200 без тела
            head_plan = stream_svc.open_vod_stream("2026-11-01_20-00", method="HEAD")
            self.assertIsInstance(head_plan, VodStreamPlan)
            self.assertEqual(head_plan.status_code, 200)
            self.assertTrue(head_plan.is_head)
            self.assertIsNone(head_plan.chunks_factory)
            self.assertEqual(head_plan.headers["Content-Length"], "10000")

            # Перемотка в начало, середину и конец файла (открытый диапазон и suffix -N)
            for rng, exp_start, exp_end in (
                ("bytes=0-127", 0, 127),
                ("bytes=4500-5999", 4500, 5999),
                ("bytes=9500-999999", 9500, 9999),
                ("bytes=9500-", 9500, 9999),
                ("bytes=-300", 9700, 9999),
            ):
                p = stream_svc.open_vod_stream("2026-11-01_20-00", method="GET", range_header=rng)
                self.assertIsInstance(p, VodStreamPlan)
                self.assertEqual(p.status_code, 206)
                exp_len = exp_end - exp_start + 1
                self.assertEqual(p.headers["Content-Length"], str(exp_len))
                self.assertEqual(p.headers["Content-Range"], f"bytes {exp_start}-{exp_end}/10000")
                self.assertEqual(b"".join(p.chunks_factory()), payload[exp_start : exp_end + 1])

            # Ошибочные Range -> 416 с Content-Range: bytes */10000
            for bad_rng in ("bytes=10000-", "bytes=500-100", "bytes=0-1,2-3", "bytes=-0", "bytes=bad", "bytes=-"):
                err = stream_svc.open_vod_stream("2026-11-01_20-00", method="GET", range_header=bad_rng)
                self.assertIsInstance(err, VodStreamError, bad_rng)
                self.assertEqual(err.status_code, 416, bad_rng)
                self.assertEqual(err.headers["Content-Range"], "bytes */10000")

    def test_remote_gdrive_streaming_range_errors_disconnect_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker: list[dict[str, Any]] = []
            mode = ["normal_range"]

            def _handler(method: str, url: str, kw: dict[str, Any]):
                del url
                params = kw.get("params") or {}
                rng = (kw.get("headers") or {}).get("Range", "")
                if mode[0] == "timeout":
                    return requests.Timeout("upstream read timed out")
                if mode[0] == "http_503":
                    return _FakeStreamResp(503, headers={"Content-Type": "text/plain"})
                if mode[0] == "html_challenge_no_uuid":
                    return _FakeStreamResp(200, headers={"Content-Type": "text/html"}, chunks=[b"<html>no uuid</html>"])
                if mode[0] == "challenge_then_206":
                    if "uuid" not in params:
                        return _FakeStreamResp(
                            200,
                            headers={"Content-Type": "text/html"},
                            chunks=[b'<form><input type="hidden" name="uuid" value="streamUuid_999"></form>'],
                        )
                    return _FakeStreamResp(
                        206 if rng else 200,
                        headers={
                            "Content-Type": "video/mp4",
                            "Content-Length": "4096" if rng else "12288",
                            **({"Content-Range": "bytes 4096-8191/12288"} if rng else {}),
                        },
                        chunks=[b"A" * 2048, b"B" * 2048] if rng else [b"C" * 4096, b"D" * 4096, b"E" * 4096],
                    )
                if mode[0] == "client_disconnect":
                    return _FakeStreamResp(
                        206,
                        headers={"Content-Type": "video/mp4", "Content-Length": "8192", "Content-Range": "bytes 0-8191/16384"},
                        chunks=[b"X" * 3000, b"Y" * 3000, b"Z" * 2192],
                    )
                return _FakeStreamResp(
                    206 if rng else 200,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": "500" if rng else "5000",
                        **({"Content-Range": "bytes 100-599/5000"} if rng else {}),
                    },
                    chunks=[b"M" * 500],
                )

            vod_svc, stream_svc, gdrive, traffic, _, tracker = self._build_services(
                Path(tmp), session_handler=_handler, tracker=tracker
            )
            vod_svc.upsert_vod(
                {
                    "id": "2026-11-02_18-00",
                    "drive_id": "1DriveStreamTest001",
                    "title": "Drive Stream",
                    "sort_key": "2026-11-02_18-00",
                }
            )

            # 1. Challenge UUID + передача точного Range upstream + сохранение точного Content-Range/Length
            mode[0] = "challenge_then_206"
            plan = stream_svc.open_vod_stream("2026-11-02_18-00", method="GET", range_header="bytes=4096-8191", download=True)
            self.assertIsInstance(plan, VodStreamPlan)
            self.assertEqual(plan.status_code, 206)
            self.assertEqual(plan.headers["Content-Range"], "bytes 4096-8191/12288")
            self.assertEqual(plan.headers["Content-Length"], "4096")
            self.assertIn('attachment; filename="2026-11-02_18-00.mp4"', plan.headers["Content-Disposition"])
            self.assertEqual(tracker[-1]["requests"][-1]["headers"].get("Range"), "bytes=4096-8191")
            body = b"".join(plan.chunks_factory())
            self.assertEqual(len(body), 4096)
            self.assertEqual(traffic[-1], ("2026-11-02_18-00", 4096))
            self.assertTrue(tracker[-1]["session"].closed)
            self.assertTrue(all(r.closed for r in tracker[-1]["session"].responses))
            self.assertEqual(gdrive.get_cached_uuid("1DriveStreamTest001"), "streamUuid_999")

            # 2. HEAD запрос немедленно закрывает upstream и session
            head_plan = stream_svc.open_vod_stream("2026-11-02_18-00", method="HEAD", range_header="bytes=4096-8191")
            self.assertIsInstance(head_plan, VodStreamPlan)
            self.assertTrue(head_plan.is_head)
            self.assertTrue(tracker[-1]["session"].closed)
            self.assertTrue(all(r.closed for r in tracker[-1]["session"].responses))

            # 3. Разрыв клиентского соединения (закрытие генератора после 1-го чанка) закрывает сессию и учитывает отданные байты
            mode[0] = "client_disconnect"
            disc_plan = stream_svc.open_vod_stream("2026-11-02_18-00", method="GET", range_header="bytes=0-8191")
            gen = disc_plan.chunks_factory()
            first_chunk = next(gen)
            self.assertEqual(len(first_chunk), 3000)
            gen.close()
            self.assertTrue(tracker[-1]["session"].closed)
            self.assertTrue(all(r.closed for r in tracker[-1]["session"].responses))
            self.assertEqual(traffic[-1], ("2026-11-02_18-00", 3000))

            # 4. Некорректные Range отклоняются локально с 416 без запроса upstream
            req_count_before = len(tracker)
            for bad in ("bytes=abc-123", "bytes=1-2,3-4", "bytes=-", "bytes=500-100"):
                err = stream_svc.open_vod_stream("2026-11-02_18-00", method="GET", range_header=bad)
                self.assertIsInstance(err, VodStreamError)
                self.assertEqual(err.status_code, 416)
            self.assertEqual(len(tracker), req_count_before)

            # 5. Таймаут, HTTP 503 и HTML без UUID -> 502 + закрытие сессий
            for bad_mode, exp_err in (
                ("timeout", "upstream_unreachable"),
                ("http_503", "upstream_unavailable"),
                ("html_challenge_no_uuid", "upstream_unavailable"),
            ):
                mode[0] = bad_mode
                err = stream_svc.open_vod_stream("2026-11-02_18-00", method="GET")
                self.assertIsInstance(err, VodStreamError)
                self.assertEqual(err.status_code, 502)
                self.assertEqual(err.error, exp_err)
                self.assertTrue(tracker[-1]["session"].closed)

    def test_boundaries_no_sql_outside_repositories_and_no_cycles(self) -> None:
        sql_re = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z_]\w*\s+SET|DELETE\s+FROM|CREATE\s+TABLE)\b",
            re.IGNORECASE | re.DOTALL,
        )
        for rel_path, allow_fastapi in (
            ("krafen_app/services/vod_stream_service.py", False),
            ("krafen_app/routes/vods.py", True),
        ):
            src = (ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(src)
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                if isinstance(node, ast.Attribute) and node.attr in {"execute", "executescript", "executemany"}:
                    self.fail(f"Direct DB call in {rel_path}")
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql_re.search(node.value):
                    self.fail(f"SQL literal in {rel_path}")
            self.assertNotIn("server", imports)
            self.assertNotIn("sqlite3", imports)
            if not allow_fastapi:
                for mod in imports:
                    self.assertFalse(mod.startswith("fastapi"), f"{rel_path} must not import fastapi ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel_path} must not import routes ({mod})")

        srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("def vod_stream(", srv_src)

        for py_file in sorted((ROOT / "krafen_app").rglob("*.py")):
            mod_name = py_file.relative_to(ROOT).as_posix()[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)

    def test_http_streaming_contracts_preserved_via_server_app(self) -> None:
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
            env["ADMIN_PASSWORD"] = "stream-http-pass"

            vod_dir = record_dir / "2026-11-10_21-00"
            vod_dir.mkdir(parents=True, exist_ok=True)
            sample = bytes((i * 7) % 251 for i in range(4096))
            (vod_dir / "video.mp4").write_bytes(sample)
            (vod_dir / "meta.json").write_text(json.dumps({"title": "Range Test VOD"}), encoding="utf-8")

            script = """
import json
from fastapi.testclient import TestClient
import server

with TestClient(server.app, base_url="https://krafen.me") as client:
    r_full = client.get("/api/vods/2026-11-10_21-00/stream")
    r_head = client.head("/api/vods/2026-11-10_21-00/stream")
    r_mid = client.get("/api/vods/2026-11-10_21-00/stream", headers={"Range": "bytes=100-299"})
    r_end = client.get("/api/vods/2026-11-10_21-00/stream", headers={"Range": "bytes=-128"})
    r_bad = client.get("/api/vods/2026-11-10_21-00/stream", headers={"Range": "bytes=999999-"})
    r_direct = client.get("/vods/2026-11-10_21-00/video.mp4", headers={"Range": "bytes=0-63"})
    r_missing = client.get("/api/vods/missing_vod_123/stream")
    bytes_buffered = server._analytics_service.buf_vods.get("2026-11-10_21-00", [0, 0, 0, 0])[3]

bytes_flushed = server._analytics_repo.read_vod_stats().get("2026-11-10_21-00", {}).get("bytes_streamed", 0)

print(json.dumps({
    "full_status": r_full.status_code,
    "full_len": len(r_full.content),
    "full_accept": r_full.headers.get("accept-ranges"),
    "head_status": r_head.status_code,
    "head_cl": r_head.headers.get("content-length"),
    "mid_status": r_mid.status_code,
    "mid_cr": r_mid.headers.get("content-range"),
    "mid_len": len(r_mid.content),
    "end_status": r_end.status_code,
    "end_cr": r_end.headers.get("content-range"),
    "bad_status": r_bad.status_code,
    "direct_status": r_direct.status_code,
    "direct_cr": r_direct.headers.get("content-range"),
    "missing_status": r_missing.status_code,
    "bytes_buffered": bytes_buffered,
    "bytes_flushed": bytes_flushed,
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
            self.assertEqual(out["full_status"], 200)
            self.assertEqual(out["full_len"], 4096)
            self.assertEqual(out["full_accept"], "bytes")
            self.assertEqual(out["head_status"], 200)
            self.assertEqual(out["head_cl"], "4096")
            self.assertEqual(out["mid_status"], 206)
            self.assertEqual(out["mid_cr"], "bytes 100-299/4096")
            self.assertEqual(out["mid_len"], 200)
            self.assertEqual(out["end_status"], 206)
            self.assertEqual(out["end_cr"], "bytes 3968-4095/4096")
            self.assertEqual(out["bad_status"], 416)
            self.assertEqual(out["direct_status"], 206)
            self.assertEqual(out["direct_cr"], "bytes 0-63/4096")
            self.assertEqual(out["missing_status"], 404)
            self.assertGreaterEqual(out["bytes_buffered"], 4096 + 200 + 128 + 64)
            self.assertGreaterEqual(out["bytes_flushed"], 4096 + 200 + 128 + 64)


if __name__ == "__main__":
    unittest.main()
