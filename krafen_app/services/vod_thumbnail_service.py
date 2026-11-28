"""Сервис генерации, кэширования, сброса и загрузки миниатюр (thumbnails) VOD."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from krafen_app.config import MIME, Settings
from krafen_app.integrations.ffmpeg import DEFAULT_MAX_THUMB_BYTES, FFmpegFrameResult
from krafen_app.security.url_safety import text
from krafen_app.services.vod_service import (
    atomic_write_jpeg,
    is_contained_dir,
    is_contained_regular_file,
    is_contained_write_target,
    is_safe_vod_name,
)

DEFAULT_MIN_SERVED_THUMB_BYTES = 513
DEFAULT_MAX_UPLOAD_THUMB_BYTES = 524_288


class VodThumbLookupPort(Protocol):
    """Узкий интерфейс доступа к VOD-каталогу и кэш-путям через `VodService`."""

    def find_local_vod(self, vod_id: str) -> Path | None: ...
    def resolve_video_file(self, folder: Path, filename: str = "video.mp4") -> Path | None: ...
    def get_drive_vod(self, vod_id: str) -> dict[str, Any] | None: ...
    def get_thumb_lock(self, vod_id: str) -> threading.Lock: ...
    def resolve_thumb_cache_path(self, vod_id: str) -> Path: ...
    def resolve_legacy_thumb_cache_path(self, vod_id: str) -> Path: ...
    def resolve_thumb_upload_target(self, vod_id: str) -> Path | None: ...
    def save_client_thumb(self, vod_id: str, raw: bytes, *, force_override: bool = False) -> tuple[int, dict[str, Any]]: ...
    def reset_vod_thumbs(self, raw_vod_id: Any) -> tuple[int, dict[str, Any], str]: ...
    def has_cached_thumb(self, vod_id: str) -> bool: ...
    def mark_thumb_source(self, vod_id: str, source: str | None) -> None: ...


class FFmpegFramePort(Protocol):
    """Узкий интерфейс извлечения кадра видео через `FFmpegClient`."""

    def is_available(self) -> bool: ...

    def extract_frame(
        self,
        input_target: str,
        dest: Path,
        seek_seconds: Sequence[int] = (180, 30, 3),
    ) -> FFmpegFrameResult: ...


class GDriveThumbPort(Protocol):
    """Узкий интерфейс получения превью и прямой ссылки потока с Google Drive."""

    def is_unreachable(self) -> bool: ...
    def download_small_bytes(self, drive_id: str, max_bytes: int = 4 * 1024 * 1024) -> bytes | None: ...
    def resolve_direct_url(self, drive_id: str) -> str | None: ...
    def fetch_thumbnail_image(self, drive_id: str, *, thumb_drive_id: str = "", max_bytes: int = 4 * 1024 * 1024) -> bytes | None: ...


@dataclass(frozen=True)
class VodThumbError:
    """Ошибка получения миниатюры VOD с HTTP-статусом."""

    status_code: int
    error: str


@dataclass(frozen=True)
class VodThumbFile:
    """Готовая локальная или закэшированная миниатюра VOD."""

    file_path: Path
    media_type: str
    headers: dict[str, str]


_is_contained_file = is_contained_regular_file


def _is_valid_downloaded_image_bytes(raw: bytes | None, *, min_bytes: int = 513, max_bytes: int = DEFAULT_MAX_THUMB_BYTES) -> bool:
    """Проверяет размер и сигнатуру изображения (JPEG/PNG/WebP), не сохраняя HTML/мусор в кэш."""
    if not raw or len(raw) < min_bytes or len(raw) > max_bytes:
        return False
    if raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9"):
        return True
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return True
    return False


def _choose_local_seek_seconds(duration_s: int) -> list[int]:
    """Выбирает временные отметки для извлечения репрезентативного кадра."""
    return [min(180, max(5, duration_s // 5)) if duration_s > 10 else 5, 1]


def _read_local_meta_thumb_hints(folder: Path) -> tuple[str, str, int]:
    """Читает безопасные `thumb_file`, `video_file` и `duration_s` из `meta.json`."""
    meta_file = folder / "meta.json"
    video_name = "video.mp4"
    thumb_name = "thumb.jpg"
    duration_s = 0
    if not is_contained_regular_file(folder, meta_file, min_bytes=2, max_bytes=1024 * 1024):
        return thumb_name, video_name, duration_s
    try:
        m = json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        return thumb_name, video_name, duration_s
    if not isinstance(m, dict):
        return thumb_name, video_name, duration_s
    raw_v = text(m.get("video_file"), 120) or "video.mp4"
    if is_safe_vod_name(raw_v):
        video_name = raw_v
    raw_t = text(m.get("thumb_file"), 120) or "thumb.jpg"
    if is_safe_vod_name(raw_t):
        thumb_name = raw_t
    try:
        duration_s = max(0, int(m.get("duration_s") or 0))
    except (TypeError, ValueError):
        duration_s = 0
    return thumb_name, video_name, duration_s


class VodThumbnailService:
    """Координирует получение, генерацию, загрузку и сброс миниатюр VOD."""

    def __init__(
        self,
        vod_lookup: VodThumbLookupPort,
        ffmpeg_client: FFmpegFramePort,
        gdrive_client: GDriveThumbPort,
        *,
        settings_provider: Callable[[], Settings],
        mime_map: dict[str, str] = MIME,
        invalidate_cache_fn: Callable[[str], int] | Callable[[], Any] | None = None,
    ) -> None:
        self._vods = vod_lookup
        self._ffmpeg = ffmpeg_client
        self._gdrive = gdrive_client
        self._settings_provider = settings_provider
        self._mime_map = mime_map
        self._invalidate_cache_fn = invalidate_cache_fn

    def _invalidate_cache(self) -> None:
        if self._invalidate_cache_fn is None:
            return
        try:
            self._invalidate_cache_fn("vods")
        except TypeError:
            self._invalidate_cache_fn()

    def _find_local_existing_thumb(self, record_dir: Path, folder: Path, thumb_name: str) -> Path | None:
        candidates: list[Path] = []
        if thumb_name and thumb_name != "thumb.jpg" and is_safe_vod_name(thumb_name):
            candidates.append(folder / thumb_name)
        candidates.append(folder / "thumb.jpg")
        for cand in candidates:
            if is_contained_regular_file(
                folder, cand, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
            ) and is_contained_regular_file(
                record_dir, cand, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
            ):
                return cand
        return None

    def get_thumbnail(self, vod_id: str) -> VodThumbFile | VodThumbError:
        """Возвращает готовую или сгенерированную миниатюру VOD с защитой от гонок и обхода путей."""
        if not is_safe_vod_name(vod_id):
            return VodThumbError(404, "not found")

        settings = self._settings_provider()
        cache_headers = {"Cache-Control": "public, max-age=86400"}
        record_dir = settings.record_dir

        folder = self._vods.find_local_vod(vod_id)
        if folder is not None:
            if not is_contained_dir(record_dir, folder):
                return VodThumbError(404, "not found")

            thumb_name, video_name, duration_s = _read_local_meta_thumb_hints(folder)
            existing = self._find_local_existing_thumb(record_dir, folder, thumb_name)
            if existing is not None:
                return VodThumbFile(
                    file_path=existing,
                    media_type=self._mime_map.get(existing.suffix.lower(), "image/jpeg"),
                    headers=cache_headers,
                )

            video = self._vods.resolve_video_file(folder, video_name)
            if video is not None:
                if not is_contained_regular_file(
                    folder, video, min_bytes=1, max_bytes=512 * 1024 * 1024 * 1024
                ) or not is_contained_regular_file(
                    record_dir, video, min_bytes=1, max_bytes=512 * 1024 * 1024 * 1024
                ):
                    return VodThumbError(404, "no thumb")

                thumb_dest = folder / "thumb.jpg"
                if not (is_contained_write_target(folder, thumb_dest) and is_contained_write_target(record_dir, thumb_dest)):
                    return VodThumbError(404, "no thumb")
                with self._vods.get_thumb_lock(vod_id):
                    existing = self._find_local_existing_thumb(record_dir, folder, thumb_name)
                    if existing is not None:
                        return VodThumbFile(
                            file_path=existing,
                            media_type=self._mime_map.get(existing.suffix.lower(), "image/jpeg"),
                            headers=cache_headers,
                        )
                    seeks = _choose_local_seek_seconds(duration_s)
                    gen_res = self._ffmpeg.extract_frame(str(video), thumb_dest, seeks)
                    if (
                        gen_res.ok
                        and is_contained_regular_file(
                            folder, thumb_dest, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
                        )
                        and is_contained_regular_file(
                            record_dir, thumb_dest, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
                        )
                    ):
                        marker = getattr(self._vods, "mark_thumb_source", None)
                        if callable(marker):
                            marker(vod_id, "generated")

                if is_contained_regular_file(
                    folder, thumb_dest, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
                ) and is_contained_regular_file(
                    record_dir, thumb_dest, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
                ):
                    return VodThumbFile(file_path=thumb_dest, media_type="image/jpeg", headers=cache_headers)
            return VodThumbError(404, "no thumb")

        row = self._vods.get_drive_vod(vod_id)
        drive_id = str(row.get("drive_id") or "").strip() if row else ""
        thumb_drive_id = str(row.get("thumb_drive_id") or "").strip() if row else ""
        if not drive_id:
            return VodThumbError(404, "not found")

        thumb_cache_dir = settings.thumb_cache_dir
        cached_path = self._vods.resolve_thumb_cache_path(vod_id)
        if not is_contained_write_target(thumb_cache_dir, cached_path):
            return VodThumbError(404, "not found")

        if is_contained_regular_file(
            thumb_cache_dir, cached_path, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
        ):
            return VodThumbFile(file_path=cached_path, media_type="image/jpeg", headers=cache_headers)

        if self._gdrive.is_unreachable():
            return VodThumbError(404, "thumb_unavailable")

        with self._vods.get_thumb_lock(vod_id):
            if is_contained_regular_file(
                thumb_cache_dir, cached_path, min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES, max_bytes=DEFAULT_MAX_THUMB_BYTES
            ):
                return VodThumbFile(file_path=cached_path, media_type="image/jpeg", headers=cache_headers)
            if self._gdrive.is_unreachable():
                return VodThumbError(404, "thumb_unavailable")

            # 1) Готовый thumb.jpg из подпапки Google Drive
            if thumb_drive_id:
                raw_thumb = self._gdrive.download_small_bytes(thumb_drive_id, max_bytes=DEFAULT_MAX_THUMB_BYTES)
                if _is_valid_downloaded_image_bytes(raw_thumb) and atomic_write_jpeg(cached_path, raw_thumb):
                    if is_contained_regular_file(
                        thumb_cache_dir,
                        cached_path,
                        min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES,
                        max_bytes=DEFAULT_MAX_THUMB_BYTES,
                    ):
                        return VodThumbFile(file_path=cached_path, media_type="image/jpeg", headers=cache_headers)

            # 2) Локальный FFmpeg по прямому потоку видео
            if self._ffmpeg.is_available():
                direct_url = self._gdrive.resolve_direct_url(drive_id)
                if direct_url:
                    res = self._ffmpeg.extract_frame(direct_url, cached_path, (180, 30, 3))
                    if res.ok and is_contained_regular_file(
                        thumb_cache_dir,
                        cached_path,
                        min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES,
                        max_bytes=DEFAULT_MAX_THUMB_BYTES,
                    ):
                        return VodThumbFile(file_path=cached_path, media_type="image/jpeg", headers=cache_headers)

            # 3) Публичное превью Google Drive (thumbnail / lh3 fallback)
            if not self._gdrive.is_unreachable():
                fallback_bytes = self._gdrive.fetch_thumbnail_image(
                    drive_id,
                    thumb_drive_id=thumb_drive_id,
                    max_bytes=DEFAULT_MAX_THUMB_BYTES,
                )
                if _is_valid_downloaded_image_bytes(fallback_bytes) and atomic_write_jpeg(cached_path, fallback_bytes):
                    if is_contained_regular_file(
                        thumb_cache_dir,
                        cached_path,
                        min_bytes=DEFAULT_MIN_SERVED_THUMB_BYTES,
                        max_bytes=DEFAULT_MAX_THUMB_BYTES,
                    ):
                        return VodThumbFile(file_path=cached_path, media_type="image/jpeg", headers=cache_headers)

        return VodThumbError(404, "thumb_unavailable")

    def has_existing_upload_target(self, vod_id: str) -> tuple[bool, bool]:
        """Возвращает `(target_exists, already_cached)` для безопасного short-circuit при POST /thumb."""
        dest = self._vods.resolve_thumb_upload_target(vod_id)
        if dest is None:
            return False, False
        settings = self._settings_provider()
        allowed_base = settings.record_dir if self._vods.find_local_vod(vod_id) is not None else settings.thumb_cache_dir
        if not is_contained_write_target(allowed_base, dest):
            return False, False
        already = is_contained_regular_file(
            allowed_base, dest, min_bytes=1025, max_bytes=DEFAULT_MAX_THUMB_BYTES
        )
        return True, already

    def save_uploaded_thumbnail(
        self,
        vod_id: str,
        raw: bytes,
        *,
        force_override: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Проверяет и атомарно сохраняет загруженное пользовательское JPEG-превью VOD."""
        dest = self._vods.resolve_thumb_upload_target(vod_id)
        if dest is None:
            return 404, {"error": "not found"}
        settings = self._settings_provider()
        allowed_base = settings.record_dir if self._vods.find_local_vod(vod_id) is not None else settings.thumb_cache_dir
        if not is_contained_write_target(allowed_base, dest):
            return 404, {"error": "not found"}

        status, payload = self._vods.save_client_thumb(vod_id, raw, force_override=force_override)
        if status == 200 and not payload.get("already"):
            self._invalidate_cache()
        return status, payload

    def reset_thumbnail(
        self,
        raw_vod_id: Any,
        *,
        regenerate: bool = False,
    ) -> tuple[int, dict[str, Any], str]:
        """Сбрасывает кэш миниатюр (с блокировкой по VOD и инвалидацией API-кэша) и опционально пересоздаёт кадр."""
        target = text(raw_vod_id, 160)
        if target == "all":
            status, body, detail = self._vods.reset_vod_thumbs("all")
            if status == 200:
                self._invalidate_cache()
            return status, body, detail

        if not is_safe_vod_name(target):
            return 400, {"error": "invalid_vod_id"}, ""

        with self._vods.get_thumb_lock(target):
            status, body, detail = self._vods.reset_vod_thumbs(target)
        if status == 200:
            self._invalidate_cache()
            if regenerate:
                regen_res = self.get_thumbnail(target)
                body = dict(body)
                body["regenerated"] = isinstance(regen_res, VodThumbFile)
        return status, body, detail
