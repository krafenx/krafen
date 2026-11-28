"""Сервис инкрементальной синхронизации VOD-каталога с Google Drive."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from krafen_app.config import Settings
from krafen_app.integrations.gdrive import (
    GDriveFolderListing,
    format_size_bytes,
    is_safe_gdrive_id,
    parse_drive_filename,
    parse_drive_folder_name,
)


class GDriveClientPort(Protocol):
    """Узкий интерфейс внешнего клиента Google Drive без утечки деталей HTTP/HTML."""

    def list_folder(self, folder_id: str) -> GDriveFolderListing: ...
    def download_small_bytes(self, drive_id: str, max_bytes: int = 8 * 1024 * 1024) -> bytes | None: ...
    def probe_file_size(self, drive_id: str) -> int: ...


class VodSyncRepositoryPort(Protocol):
    """Существующий интерфейс `VodRepository` для синхронизации `drive_vods`."""

    def list_folder_indexed(self) -> dict[str, dict[str, Any]]: ...
    def apply_sync_batch(
        self,
        prepared_rows: Sequence[dict[str, Any]],
        *,
        delete_ids: Sequence[str] = (),
    ) -> None: ...


class GDriveNotificationsPort(Protocol):
    """Существующий интерфейс `NotificationService` для оповещений о сбоях Google Drive."""

    def maybe_send_alert(
        self,
        kind: str,
        text_msg: str,
        cooldown_s: float = 3600.0,
    ) -> bool: ...


@dataclass(frozen=True)
class GDriveSyncResult:
    """Структурированный итог запуска синхронизации с Google Drive."""

    status: str  # "ok" | "busy" | "invalid_folder" | "upstream_error" | "skipped_empty_scrape" | "error"
    upserted: int = 0
    deleted: int = 0
    error_kind: str = ""
    status_code: int | None = None


def _pick_entry(
    files_by_lower: dict[str, dict[str, Any]],
    all_files: list[dict[str, Any]],
    *,
    preferred_name: str,
    default_names: tuple[str, ...],
    predicate: Callable[[str], bool],
) -> dict[str, Any] | None:
    if preferred_name and preferred_name in files_by_lower:
        return files_by_lower[preferred_name]
    for dname in default_names:
        if dname in files_by_lower:
            return files_by_lower[dname]
    for entry in all_files:
        if predicate(str(entry.get("name") or "").lower()):
            return entry
    return None


def _build_flat_vod_row(entry: dict[str, Any]) -> dict[str, Any]:
    parsed = parse_drive_filename(str(entry["name"]), str(entry["id"])[:12])
    return {
        "id": parsed["id"],
        "drive_id": entry["id"],
        "title": parsed["title"],
        "size_label": format_size_bytes(entry.get("size") or 0),
        "note": parsed["note"],
        "sort_key": parsed["sort_key"],
        "folder_drive_id": "",
        "chat_drive_id": "",
        "thumb_drive_id": "",
        "meta_drive_id": "",
        "transcript_drive_id": "",
        "game": "",
        "duration_s": 0,
        "started_at": "",
    }


class GDriveService:
    """Управляет синхронизацией подпапок и файлов Google Drive с `VodRepository`."""

    def __init__(
        self,
        client: GDriveClientPort,
        vod_repo: VodSyncRepositoryPort,
        *,
        settings_provider: Callable[[], Settings],
        notifications: GDriveNotificationsPort | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._vod_repo = vod_repo
        self._settings_provider = settings_provider
        self._notifications = notifications
        self._now_fn = now_fn

        self._sync_lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._last_sync_ts: float = 0.0
        self._consecutive_failures: int = 0
        self._poller_guard = threading.Lock()
        self._poller_started: bool = False

    @property
    def last_sync_ts(self) -> float:
        with self._sync_lock:
            return self._last_sync_ts

    def set_last_sync_ts(self, ts: float) -> None:
        with self._sync_lock:
            self._last_sync_ts = float(ts)

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def inspect_subfolder(
        self,
        folder_drive_id: str,
        folder_name: str,
        existing: dict[str, Any] | None,
        *,
        force: bool = False,
    ) -> dict[str, Any] | None:
        """Собирает запись VOD из подпапки формата `<vod_folder>/video+meta+chat+thumb+vtt`."""
        parsed_folder = parse_drive_folder_name(folder_name, folder_drive_id[:12])
        if (
            not force
            and existing
            and existing.get("drive_id")
            and existing.get("size_label")
            and (existing.get("meta_drive_id") or existing.get("thumb_drive_id"))
        ):
            return None

        listing = self._client.list_folder(folder_drive_id)
        if not listing.ok or not listing.entries:
            return None

        files_by_lower: dict[str, dict[str, Any]] = {}
        all_files: list[dict[str, Any]] = []
        for item in listing.entries:
            if item.get("kind") != "file":
                continue
            all_files.append(item)
            files_by_lower[str(item["name"]).lower()] = item

        meta_entry = files_by_lower.get("meta.json")
        meta_obj: dict[str, Any] = {}
        if meta_entry:
            raw_meta = self._client.download_small_bytes(str(meta_entry["id"]), max_bytes=256 * 1024)
            if raw_meta:
                try:
                    loaded = json.loads(raw_meta.decode("utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        meta_obj = loaded
                except Exception:
                    meta_obj = {}

        preferred_video = str(meta_obj.get("video_file") or "video.mp4").strip().lower()
        preferred_chat = str(meta_obj.get("chat_file") or "chat.jsonl").strip().lower()
        preferred_thumb = str(meta_obj.get("thumb_file") or "thumb.jpg").strip().lower()
        preferred_transcript = str(meta_obj.get("transcript_file") or "transcript.vtt").strip().lower()

        video_entry = _pick_entry(
            files_by_lower,
            all_files,
            preferred_name=preferred_video,
            default_names=("video.mp4",),
            predicate=lambda low: low.endswith((".mp4", ".mkv", ".webm", ".mov"))
            and not re.search(r"\.part\d+\.mp4$", low),
        )
        if not video_entry:
            return None

        chat_entry = _pick_entry(
            files_by_lower,
            all_files,
            preferred_name=preferred_chat,
            default_names=("chat.jsonl",),
            predicate=lambda low: low.endswith(".jsonl"),
        )
        thumb_entry = _pick_entry(
            files_by_lower,
            all_files,
            preferred_name=preferred_thumb,
            default_names=("thumb.jpg",),
            predicate=lambda low: low.startswith("thumb.") and low.endswith((".jpg", ".jpeg", ".png", ".webp")),
        ) or _pick_entry(
            files_by_lower,
            all_files,
            preferred_name="",
            default_names=(),
            predicate=lambda low: low.endswith((".jpg", ".jpeg", ".png", ".webp")),
        )
        transcript_entry = _pick_entry(
            files_by_lower,
            all_files,
            preferred_name=preferred_transcript,
            default_names=("transcript.vtt", "subtitles.vtt"),
            predicate=lambda low: low.endswith(".vtt"),
        )

        raw_title = str(meta_obj.get("title") or "").strip()
        title = (raw_title or parsed_folder["fallback_title"] or "Запись стрима")[:260]
        game = str(meta_obj.get("game") or "").strip()[:120]
        note = str(meta_obj.get("note") or "").strip()[:180]
        started_at = str(meta_obj.get("started_at") or meta_obj.get("record_started_at") or "").strip()[:64]
        try:
            duration_s = max(0, int(float(meta_obj.get("duration_s") or 0)))
        except (TypeError, ValueError):
            duration_s = 0

        size_label = str(meta_obj.get("size_label") or "").strip()[:40]
        if not size_label:
            size_bytes = video_entry.get("size") or meta_obj.get("size_bytes") or 0
            try:
                size_bytes = int(size_bytes)
            except (TypeError, ValueError):
                size_bytes = 0
            if size_bytes <= 0:
                size_bytes = self._client.probe_file_size(str(video_entry["id"]))
            size_label = format_size_bytes(size_bytes)

        return {
            "id": parsed_folder["id"],
            "drive_id": video_entry["id"],
            "title": title,
            "size_label": size_label,
            "note": note,
            "sort_key": parsed_folder["sort_key"],
            "folder_drive_id": folder_drive_id,
            "chat_drive_id": str(chat_entry["id"]) if chat_entry else "",
            "thumb_drive_id": str(thumb_entry["id"]) if thumb_entry else "",
            "meta_drive_id": str(meta_entry["id"]) if meta_entry else "",
            "transcript_drive_id": str(transcript_entry["id"]) if transcript_entry else "",
            "game": game,
            "duration_s": duration_s,
            "started_at": started_at,
        }

    def sync_folder(self, folder_id: str | None = None, *, force: bool = False) -> GDriveSyncResult:
        """Синхронизирует корневую папку Google Drive с таблицей `drive_vods` без удаления при сбоях."""
        target_folder = str(folder_id if folder_id is not None else self._settings_provider().gdrive_folder_id or "").strip()
        if not is_safe_gdrive_id(target_folder):
            return GDriveSyncResult(status="invalid_folder")
        if not self._worker_lock.acquire(blocking=False):
            return GDriveSyncResult(status="busy")

        try:
            listing = self._client.list_folder(target_folder)
            if not listing.ok:
                self._consecutive_failures += 1
                if self._consecutive_failures >= 3 and self._notifications is not None:
                    self._notifications.maybe_send_alert(
                        "gdrive_sync",
                        f"[krafen.me] Google Drive VOD sync не отвечает ({self._consecutive_failures} попытки подряд)",
                        cooldown_s=7200.0,
                    )
                return GDriveSyncResult(
                    status="upstream_error",
                    error_kind=listing.error_kind,
                    status_code=listing.status_code,
                )

            self._consecutive_failures = 0
            top_entries = listing.entries
            if not top_entries and not listing.used_api_key:
                return GDriveSyncResult(status="skipped_empty_scrape")

            existing_rows = self._vod_repo.list_folder_indexed()
            prepared_rows: list[dict[str, Any]] = []
            seen_folder_ids: set[str] = set()

            for entry in top_entries:
                kind = entry.get("kind")
                if kind == "folder":
                    f_id = str(entry["id"])
                    seen_folder_ids.add(f_id)
                    sub_row = self.inspect_subfolder(
                        f_id,
                        str(entry["name"]),
                        existing_rows.get(f_id),
                        force=force,
                    )
                    if sub_row is not None:
                        prepared_rows.append(sub_row)
                elif kind == "file":
                    plain_title = str(entry["name"])
                    if plain_title.lower().endswith((".mp4", ".mkv", ".webm", ".mov")):
                        prepared_rows.append(_build_flat_vod_row(entry))

            delete_ids = (
                [
                    str(old_row["id"])
                    for old_folder_id, old_row in existing_rows.items()
                    if old_folder_id not in seen_folder_ids
                ]
                if top_entries
                else []
            )
            self._vod_repo.apply_sync_batch(prepared_rows, delete_ids=delete_ids)
            return GDriveSyncResult(status="ok", upserted=len(prepared_rows), deleted=len(delete_ids))
        except Exception as exc:
            return GDriveSyncResult(status="error", error_kind=type(exc).__name__)
        finally:
            self._worker_lock.release()

    def maybe_sync(self, force: bool = False) -> bool:
        """Запускает синхронизацию не чаще порога кулдауна (12с при `force`, 60с в фоне)."""
        folder_id = (self._settings_provider().gdrive_folder_id or "").strip()
        if not folder_id:
            return False
        now = self._now_fn()
        min_interval = 12.0 if force else 60.0
        with self._sync_lock:
            if now - self._last_sync_ts < min_interval:
                return False
            self._last_sync_ts = now
        if force:
            self.sync_folder(folder_id, force=True)
        else:
            threading.Thread(
                target=self.sync_folder,
                args=(folder_id,),
                kwargs={"force": False},
                name="gdrive-sync-once",
                daemon=True,
            ).start()
        return True

    def start_poller(self, *, interval_s: float = 90.0) -> None:
        """Однократно запускает фоновый опрос Google Drive раз в `interval_s` секунд."""
        folder_id = (self._settings_provider().gdrive_folder_id or "").strip()
        if not folder_id:
            return
        with self._poller_guard:
            if self._poller_started:
                return
            self._poller_started = True

        def _poller() -> None:
            self.maybe_sync(force=False)
            while True:
                time.sleep(interval_s)
                self.maybe_sync(force=False)

        threading.Thread(target=_poller, name="gdrive-vods-poller", daemon=True).start()
