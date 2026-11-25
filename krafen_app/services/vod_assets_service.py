"""Сервис чатов (JSONL) и транскриптов (WebVTT) VOD с защитой от обхода путей и лимитами размера."""

from __future__ import annotations

import json
import math
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from krafen_app.config import MIME, Settings
from krafen_app.security.url_safety import text
from krafen_app.services.vod_service import (
    is_safe_vod_name,
    parse_webvtt_cues,
    vod_cache_stem,
)

DEFAULT_MAX_CHAT_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_TRANSCRIPT_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_CHAT_MESSAGES = 50_000


class VodAssetsLookupPort(Protocol):
    """Узкий интерфейс поиска локального и Drive VOD через `VodService`."""

    def find_local_vod(self, vod_id: str) -> Path | None: ...
    def get_drive_vod(self, vod_id: str) -> dict[str, Any] | None: ...


class GDriveAssetsPort(Protocol):
    """Узкий интерфейс скачивания мелких файлов Google Drive (`chat.jsonl`, `transcript.vtt`)."""

    def download_small_bytes(self, drive_id: str, max_bytes: int = 8 * 1024 * 1024) -> bytes | None: ...


@dataclass(frozen=True)
class VodAssetError:
    """Контролируемая ошибка чтения ресурса VOD с HTTP-статусом."""

    status_code: int
    error: str


@dataclass(frozen=True)
class VodChatAsset:
    """Подготовленный ответ для `/api/vods/{vod_id}/chat` (файл на диске или байты в памяти)."""

    media_type: str
    headers: dict[str, str]
    file_path: Path | None = None
    raw_bytes: bytes | None = None


@dataclass(frozen=True)
class VodTranscriptAsset:
    """Подготовленный ответ для `/api/vods/{vod_id}/transcript` (`cues` JSON или сырой `text/vtt`)."""

    is_vtt: bool
    cues: list[dict[str, Any]] | None = None
    raw_vtt_bytes: bytes | None = None


def _is_contained_regular_file(base_dir: Path, candidate: Path) -> bool:
    """Проверяет, что `candidate` — обычный файл строго внутри `base_dir` (защита от Path Traversal/symlink)."""
    try:
        base_resolved = base_dir.resolve()
        cand_resolved = candidate.resolve()
        if not cand_resolved.is_relative_to(base_resolved):
            return False
        return cand_resolved.is_file()
    except OSError:
        return False


def _parse_chat_timestamp(value: Any) -> float:
    try:
        num = float(value if value is not None else 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num) or num < 0:
        return 0.0
    return round(num, 2)


def normalize_chat_message(raw_obj: Any) -> dict[str, Any] | None:
    """Нормализует одно сообщение чата из JSONL; возвращает `None` для пустых/некорректных записей."""
    if not isinstance(raw_obj, dict):
        return None
    msg_text = text(raw_obj.get("msg") if "msg" in raw_obj else (raw_obj.get("message") or raw_obj.get("text")), 500)
    if not msg_text:
        return None
    raw_ts = raw_obj.get("offset_s")
    if raw_ts is None:
        raw_ts = raw_obj.get("t") if "t" in raw_obj else (raw_obj.get("time") or raw_obj.get("timestamp_s"))
    author = text(raw_obj.get("user") or raw_obj.get("author") or raw_obj.get("name"), 80) or "аноним"
    out: dict[str, Any] = {
        "offset_s": _parse_chat_timestamp(raw_ts),
        "user": author,
        "msg": msg_text,
    }
    color = text(raw_obj.get("color"), 32)
    if color:
        out["color"] = color
    return out


def parse_chat_jsonl(
    raw_text: str,
    *,
    max_messages: int = DEFAULT_MAX_CHAT_MESSAGES,
) -> list[dict[str, Any]]:
    """Разбирает NDJSON/JSONL лог чата, игнорируя битые строки и ограничивая объём."""
    if not raw_text or not raw_text.strip():
        return []
    messages: list[dict[str, Any]] = []
    limit = max(1, int(max_messages))
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except Exception:
            continue
        norm = normalize_chat_message(parsed)
        if norm is not None:
            messages.append(norm)
            if len(messages) >= limit:
                break
    return messages


def _atomic_write_cache_bytes(dest: Path, payload: bytes, suffix: str) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{secrets.token_hex(4)}{suffix}")
    try:
        tmp.write_bytes(payload)
        tmp.replace(dest)
        return True
    except OSError:
        return False
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class VodAssetsService:
    """Управляет безопасным чтением, нормализацией и выдачей чатов и субтитров VOD."""

    def __init__(
        self,
        vod_lookup: VodAssetsLookupPort,
        gdrive_client: GDriveAssetsPort,
        *,
        settings_provider: Callable[[], Settings],
        mime_map: dict[str, str] = MIME,
        max_chat_bytes: int = DEFAULT_MAX_CHAT_BYTES,
        max_transcript_bytes: int = DEFAULT_MAX_TRANSCRIPT_BYTES,
    ) -> None:
        self._vods = vod_lookup
        self._gdrive = gdrive_client
        self._settings_provider = settings_provider
        self._mime_map = mime_map
        self._max_chat_bytes = max(1024, int(max_chat_bytes))
        self._max_transcript_bytes = max(1024, int(max_transcript_bytes))

    def get_chat_asset(self, vod_id: str) -> VodChatAsset | VodAssetError:
        """Возвращает локальный, кэшированный или загруженный с Drive файл чата `chat.jsonl`."""
        if not is_safe_vod_name(vod_id):
            return VodAssetError(404, "not found")

        settings = self._settings_provider()
        media_type = self._mime_map.get(".jsonl", "application/x-ndjson")
        chat_headers = {"X-Content-Type-Options": "nosniff"}

        folder = self._vods.find_local_vod(vod_id)
        if folder is not None:
            chat_path = folder / "chat.jsonl"
            if _is_contained_regular_file(settings.record_dir, chat_path):
                try:
                    if chat_path.stat().st_size > self._max_chat_bytes:
                        return VodAssetError(413, "chat_too_large")
                except OSError:
                    return VodAssetError(404, "no chat")
                return VodChatAsset(media_type=media_type, headers=chat_headers, file_path=chat_path)

        row = self._vods.get_drive_vod(vod_id)
        chat_drive_id = str(row.get("chat_drive_id") or "").strip() if row else ""
        if not chat_drive_id:
            return VodAssetError(404, "no chat")

        cache_dir = settings.chat_cache_dir
        cached_chat = cache_dir / f"{vod_cache_stem(vod_id)}.jsonl"
        pub_headers = {"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"}
        if _is_contained_regular_file(cache_dir, cached_chat):
            try:
                sz = cached_chat.stat().st_size
                if 0 < sz <= self._max_chat_bytes:
                    return VodChatAsset(media_type=media_type, headers=pub_headers, file_path=cached_chat)
            except OSError:
                pass

        raw_chat = self._gdrive.download_small_bytes(chat_drive_id, max_bytes=self._max_chat_bytes)
        if not raw_chat:
            return VodAssetError(502, "chat_unavailable")
        if len(raw_chat) > self._max_chat_bytes:
            return VodAssetError(413, "chat_too_large")

        if _atomic_write_cache_bytes(cached_chat, raw_chat, ".jsonl") and _is_contained_regular_file(cache_dir, cached_chat):
            return VodChatAsset(media_type=media_type, headers=pub_headers, file_path=cached_chat)
        return VodChatAsset(media_type=media_type, headers=chat_headers, raw_bytes=raw_chat)

    def read_chat_messages(
        self,
        vod_id: str,
        *,
        max_messages: int = DEFAULT_MAX_CHAT_MESSAGES,
    ) -> list[dict[str, Any]]:
        """Читает и нормализует сообщения чата VOD из JSONL без падения на битых строках."""
        asset = self.get_chat_asset(vod_id)
        if isinstance(asset, VodAssetError):
            return []
        if asset.raw_bytes is not None:
            raw_bytes = asset.raw_bytes
        elif asset.file_path is not None:
            try:
                raw_bytes = asset.file_path.read_bytes()
            except OSError:
                return []
        else:
            return []
        return parse_chat_jsonl(raw_bytes.decode("utf-8", errors="replace"), max_messages=max_messages)

    def get_transcript_asset(
        self,
        vod_id: str,
        *,
        output_format: str = "json",
    ) -> VodTranscriptAsset | VodAssetError:
        """Возвращает нормализованные реплики WebVTT или сырой текст VTT."""
        if not is_safe_vod_name(vod_id):
            return VodAssetError(404, "not found")

        settings = self._settings_provider()
        raw_vtt: bytes | None = None

        folder = self._vods.find_local_vod(vod_id)
        if folder is not None:
            for fn in ("transcript.vtt", "subtitles.vtt"):
                cand = folder / fn
                if _is_contained_regular_file(settings.record_dir, cand):
                    try:
                        if cand.stat().st_size > self._max_transcript_bytes:
                            return VodAssetError(413, "transcript_too_large")
                        raw_vtt = cand.read_bytes()
                    except OSError:
                        raw_vtt = None
                    break

        if raw_vtt is None:
            row = self._vods.get_drive_vod(vod_id)
            tr_drive_id = str(row.get("transcript_drive_id") or "").strip() if row else ""
            if not tr_drive_id:
                return VodTranscriptAsset(is_vtt=False, cues=[])

            cache_dir = settings.chat_cache_dir
            cached_vtt = cache_dir / f"sub_{vod_cache_stem(vod_id)}.vtt"
            if _is_contained_regular_file(cache_dir, cached_vtt):
                try:
                    sz = cached_vtt.stat().st_size
                    if 0 < sz <= self._max_transcript_bytes:
                        raw_vtt = cached_vtt.read_bytes()
                except OSError:
                    raw_vtt = None

            if raw_vtt is None:
                raw_vtt = self._gdrive.download_small_bytes(tr_drive_id, max_bytes=self._max_transcript_bytes)
                if raw_vtt and len(raw_vtt) <= self._max_transcript_bytes:
                    _atomic_write_cache_bytes(cached_vtt, raw_vtt, ".vtt")

        if not raw_vtt:
            return VodTranscriptAsset(is_vtt=False, cues=[])
        if len(raw_vtt) > self._max_transcript_bytes:
            return VodAssetError(413, "transcript_too_large")

        vtt_str = raw_vtt.decode("utf-8", errors="replace")
        if output_format == "vtt":
            return VodTranscriptAsset(is_vtt=True, raw_vtt_bytes=vtt_str.encode("utf-8"))
        return VodTranscriptAsset(is_vtt=False, cues=parse_webvtt_cues(vtt_str))
