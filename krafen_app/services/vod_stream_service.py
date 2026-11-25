"""Доменный сервис потоковой передачи локальных и Google Drive VOD с поддержкой HTTP Range."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import requests

from krafen_app.config import MIME
from krafen_app.integrations.gdrive import (
    GDriveError,
    GDriveHTTPError,
    GDriveNetworkError,
    GDriveStreamResponse,
    GDriveTimeoutError,
    is_safe_gdrive_id,
)
from krafen_app.services.analytics_service import VodTrafficRecorder

_STREAM_CHUNK_SIZE = 64 * 1024
_REMOTE_RANGE_RE = re.compile(r"^bytes=(\d{0,16})-(\d{0,16})$", re.IGNORECASE)


class VodStreamLookupPort(Protocol):
    """Узкий интерфейс разрешения VOD-источника через `VodService` без импорта БД."""

    def find_local_vod(self, vod_id: str) -> Path | None: ...
    def resolve_video_file(self, folder: Path, filename: str = "video.mp4") -> Path | None: ...
    def resolve_drive_id(self, vod_id: str) -> str | None: ...


class GDriveStreamClientPort(Protocol):
    """Узкий интерфейс upstream-стриминга `GDriveClient` без утечки деталей HTTP/сессии."""

    def open_stream(
        self,
        drive_id: str,
        *,
        method: str = "GET",
        range_header: str = "",
    ) -> GDriveStreamResponse: ...


@dataclass(frozen=True)
class VodStreamError:
    """Контролируемая ошибка потокового ответа с HTTP-статусом и заголовками."""

    status_code: int
    error: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class VodStreamPlan:
    """Подготовленный потоковый или HEAD-ответ для транспортного маршрута."""

    status_code: int
    media_type: str
    headers: dict[str, str]
    is_head: bool
    chunks_factory: Callable[[], Iterator[bytes]] | None = None
    close_fn: Callable[[], None] = lambda: None


def parse_local_byte_range(size: int, range_header: str) -> tuple[bool, int, int, int, str]:
    """Разбирает одиночный заголовок `Range: bytes=...` для локального файла."""
    if not range_header or not range_header.lower().startswith("bytes="):
        return True, 200, 0, max(0, size - 1), ""
    if size <= 0:
        return False, 416, 0, 0, "range not satisfiable"

    raw_range = range_header[6:].strip()
    if "," in raw_range or "-" not in raw_range:
        return False, 416, 0, 0, "bad range"

    start_s, _, end_s = raw_range.partition("-")
    start_s, end_s = start_s.strip(), end_s.strip()
    if not start_s and not end_s:
        return False, 416, 0, 0, "bad range"

    try:
        if not start_s:
            suffix_len = int(end_s)
            if suffix_len <= 0:
                return False, 416, 0, 0, "range not satisfiable"
            start = max(0, size - suffix_len)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
            if start < 0 or start >= size or end < start:
                return False, 416, 0, 0, "range not satisfiable"
            end = min(end, size - 1)
    except ValueError:
        return False, 416, 0, 0, "bad range"

    return True, 206, start, end, ""


def validate_remote_range_header(range_header: str) -> str | None:
    """Проверяет заголовок `Range` перед проксированием в Google Drive; `None` при ошибке."""
    cleaned = (range_header or "").strip()
    if not cleaned:
        return ""
    m = _REMOTE_RANGE_RE.fullmatch(cleaned)
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return None
    if start_s and end_s and int(end_s) < int(start_s):
        return None
    return cleaned


class VodStreamService:
    """Координирует локальный и Google Drive Range-стриминг VOD с учётом трафика."""

    def __init__(
        self,
        vod_lookup: VodStreamLookupPort,
        gdrive_client: GDriveStreamClientPort,
        *,
        traffic_recorder: VodTrafficRecorder | None = None,
        mime_map: dict[str, str] = MIME,
        chunk_size: int = _STREAM_CHUNK_SIZE,
    ) -> None:
        self._vods = vod_lookup
        self._gdrive = gdrive_client
        self._traffic_recorder = traffic_recorder
        self._mime_map = mime_map
        self._chunk_size = max(4096, int(chunk_size))

    def _record_bytes(self, vod_id: str, byte_count: int) -> None:
        if byte_count > 0 and self._traffic_recorder is not None:
            with contextlib.suppress(Exception):
                self._traffic_recorder(vod_id, byte_count)

    def _read_local_video_filename(self, folder: Path) -> str:
        meta_path = folder / "meta.json"
        if meta_path.is_file():
            try:
                meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(meta_obj, dict):
                    return str(meta_obj.get("video_file") or "video.mp4")
            except Exception:
                pass
        return "video.mp4"

    def open_local_video_stream(
        self,
        vod_id: str,
        filename: str,
        *,
        method: str = "GET",
        range_header: str = "",
        download: bool = False,
        include_download_disposition: bool = False,
    ) -> VodStreamPlan | VodStreamError:
        """Открывает поток локального видеофайла VOD с точным соблюдением HTTP Range."""
        folder = self._vods.find_local_vod(vod_id)
        if not folder:
            return VodStreamError(404, "not found")
        video = self._vods.resolve_video_file(folder, filename or "video.mp4")
        if not video:
            return VodStreamError(404, "not found")

        size = video.stat().st_size
        ok, status_code, start, end, err = parse_local_byte_range(size, (range_header or "").strip())
        if not ok:
            return VodStreamError(416, err, {"Content-Range": f"bytes */{size}"})

        media_type = self._mime_map.get(video.suffix.lower(), "video/mp4")
        length = (end - start + 1) if size > 0 else 0
        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        if include_download_disposition:
            dl_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", vod_id)[:80].strip("_.") or "stream"
            headers["X-Content-Type-Options"] = "nosniff"
            headers["Content-Disposition"] = f'attachment; filename="{dl_name}.mp4"' if download else "inline"

        if method.upper() == "HEAD":
            return VodStreamPlan(
                status_code=status_code,
                media_type=media_type,
                headers=headers,
                is_head=True,
                chunks_factory=None,
            )

        chunk_limit = self._chunk_size

        def _iterate_file() -> Iterator[bytes]:
            sent = 0
            try:
                with video.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(chunk_limit, remaining))
                        if not chunk:
                            break
                        sent += len(chunk)
                        remaining -= len(chunk)
                        yield chunk
            finally:
                self._record_bytes(vod_id, sent)

        return VodStreamPlan(
            status_code=status_code,
            media_type=media_type,
            headers=headers,
            is_head=False,
            chunks_factory=_iterate_file,
        )

    def open_vod_stream(
        self,
        vod_id: str,
        *,
        method: str = "GET",
        range_header: str = "",
        download: bool = False,
    ) -> VodStreamPlan | VodStreamError:
        """Выбирает локальный или Google Drive источник и готовит потоковую отдачу."""
        folder = self._vods.find_local_vod(vod_id)
        if folder is not None:
            video_name = self._read_local_video_filename(folder)
            return self.open_local_video_stream(
                vod_id,
                video_name,
                method=method,
                range_header=range_header,
                download=download,
                include_download_disposition=download,
            )

        drive_id = self._vods.resolve_drive_id(vod_id)
        if not drive_id or not is_safe_gdrive_id(drive_id):
            return VodStreamError(404, "not found")

        valid_range = validate_remote_range_header(range_header)
        if valid_range is None:
            return VodStreamError(416, "bad range")

        req_method = method.upper()
        try:
            upstream_stream = self._gdrive.open_stream(
                drive_id,
                method=req_method,
                range_header=valid_range,
            )
        except (GDriveTimeoutError, GDriveNetworkError):
            return VodStreamError(502, "upstream_unreachable")
        except GDriveHTTPError as exc:
            if exc.status_code == 416:
                return VodStreamError(416, "range not satisfiable")
            return VodStreamError(502, "upstream_unavailable")
        except GDriveError:
            return VodStreamError(502, "upstream_unavailable")

        dl_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", vod_id)[:80].strip("_.") or "stream"
        out_headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="{dl_name}.mp4"' if download else "inline",
        }
        for h_name in ("Content-Length", "Content-Range"):
            val = upstream_stream.headers.get(h_name)
            if val:
                out_headers[h_name] = val

        if req_method == "HEAD":
            upstream_stream.close()
            return VodStreamPlan(
                status_code=upstream_stream.status_code,
                media_type=upstream_stream.media_type,
                headers=out_headers,
                is_head=True,
                chunks_factory=None,
            )

        chunk_size = self._chunk_size

        def _iterate_upstream() -> Iterator[bytes]:
            sent = 0
            try:
                for chunk in upstream_stream.iter_chunks(chunk_size):
                    if chunk:
                        sent += len(chunk)
                        yield chunk
            except (requests.RequestException, OSError):
                return
            finally:
                self._record_bytes(vod_id, sent)
                upstream_stream.close()

        return VodStreamPlan(
            status_code=upstream_stream.status_code,
            media_type=upstream_stream.media_type,
            headers=out_headers,
            is_head=False,
            chunks_factory=_iterate_upstream,
            close_fn=upstream_stream.close,
        )
