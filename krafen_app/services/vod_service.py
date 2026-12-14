"""Доменный сервис управления VOD-каталогом, метаданными, пользовательскими правками и превью."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from krafen_app.config import Settings
from krafen_app.security.url_safety import text
from krafen_app.services.analytics_service import VodTrafficRecorder
from krafen_app.services.collections_service import safe_int


class VodRepositoryPort(Protocol):
    """Узкий интерфейс хранилища таблицы `drive_vods`."""

    def list_all(self) -> list[dict[str, Any]]: ...
    def list_folder_indexed(self) -> dict[str, dict[str, Any]]: ...
    def get_by_id(self, vod_id: str) -> dict[str, Any] | None: ...
    def get_drive_id(self, vod_id: str) -> str | None: ...
    def upsert(self, row_data: dict[str, Any]) -> None: ...
    def delete_by_id(self, vod_id: str) -> bool: ...
    def apply_sync_batch(
        self,
        prepared_rows: Sequence[dict[str, Any]],
        *,
        delete_ids: Sequence[str] = (),
    ) -> None: ...


class VodOverridesPort(Protocol):
    """Узкий интерфейс хранения пользовательских правок `vod_overrides`."""

    def read_vod_overrides(self) -> dict[str, dict[str, Any]]: ...
    def write_vod_overrides(self, overrides: dict[str, dict[str, Any]]) -> None: ...
    def update_vod_overrides(
        self,
        mutator: Callable[[dict[str, dict[str, Any]]], dict[str, dict[str, Any]]],
    ) -> dict[str, dict[str, Any]]: ...


class VodNotificationsPort(Protocol):
    """Узкий интерфейс уведомлений для событий VOD без привязки к Admin/Routes."""

    def maybe_send_alert(
        self,
        kind: str,
        text_msg: str,
        cooldown_s: float = 3600.0,
    ) -> bool: ...


def is_safe_vod_name(value: str) -> bool:
    """Проверяет, что имя файла или идентификатор VOD не содержит обхода путей и управляющих символов."""
    if not value or len(value) > 200 or "\x00" in value:
        return False
    if (
        value in {".", ".."}
        or ".." in value
        or "/" in value
        or "\\" in value
        or value.startswith((".", " "))
        or value.endswith((".", " "))
    ):
        return False
    return re.fullmatch(r"[\w. -]+", value, flags=re.UNICODE) is not None


def vod_cache_stem(vod_id: str) -> str:
    """Возвращает безопасное имя файла кэша для заданного `vod_id`."""
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", vod_id) and ".." not in vod_id:
        return vod_id
    prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", vod_id)[:48].strip("_") or "vod"
    digest = hashlib.sha1(vod_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def parse_vod_chapters(raw_chapters: Any) -> list[dict[str, Any]]:
    """Нормализует и сортирует главы VOD из `meta.json`."""
    if not isinstance(raw_chapters, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw_chapters[:40]:
        if isinstance(entry, dict):
            sec = max(0, safe_int(entry.get("t") if "t" in entry else entry.get("time"), 0))
            title = text(entry.get("title") or entry.get("label") or entry.get("name"), 120)
            if title:
                out.append({"t": sec, "title": title})
    return sorted(out, key=lambda x: x["t"])


def parse_vtt_seconds(raw_ts: str) -> float:
    """Преобразует временную метку WebVTT (`HH:MM:SS.mmm`) в секунды."""
    part = raw_ts.strip().replace(",", ".")
    segs = part.split(":")
    try:
        if len(segs) == 3:
            val = int(segs[0]) * 3600 + int(segs[1]) * 60 + float(segs[2])
        elif len(segs) == 2:
            val = int(segs[0]) * 60 + float(segs[1])
        else:
            val = float(segs[0])
    except ValueError:
        return 0.0
    if not math.isfinite(val) or val < 0:
        return 0.0
    return val


def parse_webvtt_cues(vtt_text: str) -> list[dict[str, Any]]:
    """Разбирает WebVTT-субтитры в список реплик с таймкодами."""
    cues: list[dict[str, Any]] = []
    blocks = re.split(r"\r?\n\s*\r?\n", vtt_text.strip())
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines or lines[0].upper().startswith(("WEBVTT", "NOTE", "STYLE")):
            continue
        ts_idx = 0 if "-->" in lines[0] else (1 if len(lines) > 1 and "-->" in lines[1] else -1)
        if ts_idx < 0:
            continue
        start_s, _, end_rest = lines[ts_idx].partition("-->")
        end_s = end_rest.strip().split()[0] if end_rest.strip() else "0"
        cue_txt = " ".join(lines[ts_idx + 1 :]).strip()
        if not cue_txt:
            continue
        cues.append(
            {
                "start": round(parse_vtt_seconds(start_s), 2),
                "end": round(parse_vtt_seconds(end_s), 2),
                "text": cue_txt[:300],
            }
        )
    return cues[:6000]


def _check_no_symlinks_under(base_dir: Path, candidate: Path) -> tuple[bool, Path, Path]:
    """Проверяет, что все сегменты пути строго ниже `base_dir` не содержат `..` и symlink."""
    try:
        base_resolved = base_dir.resolve()
    except OSError:
        return False, base_dir, candidate

    rel_parts: tuple[str, ...] | None = None
    anchor: Path | None = None
    try:
        rel_parts = candidate.relative_to(base_dir).parts
        anchor = base_dir
    except ValueError:
        try:
            rel_parts = candidate.relative_to(base_resolved).parts
            anchor = base_resolved
        except ValueError:
            return False, base_resolved, candidate

    if not rel_parts or anchor is None:
        return False, base_resolved, candidate

    cur = anchor
    for part in rel_parts:
        if part in ("", ".", ".."):
            return False, base_resolved, candidate
        cur = cur / part
        try:
            if cur.is_symlink():
                return False, base_resolved, candidate
        except OSError:
            return False, base_resolved, candidate

    try:
        cand_resolved = candidate.resolve()
        if cand_resolved == base_resolved or not cand_resolved.is_relative_to(base_resolved):
            return False, base_resolved, cand_resolved
        return True, base_resolved, cand_resolved
    except OSError:
        return False, base_resolved, candidate


def is_contained_dir(base_dir: Path, candidate: Path) -> bool:
    """Проверяет, что `candidate` — реальная подпапка строго внутри `base_dir` без symlink."""
    ok, _, cand_resolved = _check_no_symlinks_under(base_dir, candidate)
    if not ok:
        return False
    try:
        return cand_resolved.is_dir()
    except OSError:
        return False


def is_contained_regular_file(
    base_dir: Path,
    candidate: Path,
    *,
    min_bytes: int = 0,
    max_bytes: int | None = None,
) -> bool:
    """Проверяет, что `candidate` — обычный файл строго внутри `base_dir` без symlink в пути."""
    ok, _, cand_resolved = _check_no_symlinks_under(base_dir, candidate)
    if not ok:
        return False
    try:
        if not cand_resolved.is_file():
            return False
        if min_bytes > 0 or max_bytes is not None:
            sz = cand_resolved.stat().st_size
            if sz < min_bytes:
                return False
            if max_bytes is not None and sz > max_bytes:
                return False
        return True
    except OSError:
        return False


def is_contained_write_target(base_dir: Path, dest: Path) -> bool:
    """Проверяет, что путь записи `dest` (в т.ч. несуществующий) лежит строго в `base_dir` без symlink."""
    ok, base_resolved, cand_resolved = _check_no_symlinks_under(base_dir, dest)
    if not ok:
        return False
    parent = dest.parent
    try:
        parent_res = parent.resolve()
        if parent_res != base_resolved and not parent_res.is_relative_to(base_resolved):
            return False
        if cand_resolved.exists() and cand_resolved.is_dir():
            return False
        return True
    except OSError:
        return False


def atomic_write_jpeg(dest: Path, payload: bytes) -> bool:
    """Атомарно записывает JPEG-превью через временный файл без перехода по symlink."""
    try:
        if dest.is_symlink():
            return False
    except OSError:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{secrets.token_hex(4)}.jpg")
    try:
        if tmp.is_symlink():
            return False
        tmp.write_bytes(payload)
        if dest.is_symlink():
            return False
        tmp.replace(dest)
        return True
    except OSError:
        return False
    finally:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink(missing_ok=True)


def _apply_vod_override(
    entry: dict[str, Any],
    ov: dict[str, Any] | None,
    *,
    include_hidden: bool,
) -> dict[str, Any] | None:
    """Применяет `vod_overrides` к записи каталога и возвращает её либо `None` для скрытой записи."""
    is_hidden = bool(ov and ov.get("hidden"))
    if is_hidden and not include_hidden:
        return None
    out = dict(entry)
    orig_title = str(out.get("title") or "")
    orig_note = str(out.get("note") or "")
    custom_title = text(ov.get("custom_title"), 260) if ov else ""
    custom_note = text(ov.get("custom_note"), 180) if ov else ""
    if custom_title:
        out["title"] = custom_title
    if custom_note:
        out["note"] = custom_note
    if include_hidden:
        out["orig_title"] = orig_title
        out["orig_note"] = orig_note
        out["custom_title"] = custom_title
        out["custom_note"] = custom_note
        out["hidden"] = is_hidden
    return out


def _drive_row_to_vod_entry(row: dict[str, Any]) -> dict[str, Any]:
    """Преобразует строку таблицы `drive_vods` в элемент публичного API-ответа."""
    vid = str(row["id"])
    q_vid = quote(vid, safe="")
    drive_id = str(row["drive_id"])
    thumb_drive_id = str(row.get("thumb_drive_id") or "")
    chat_drive_id = str(row.get("chat_drive_id") or "")
    folder_drive_id = str(row.get("folder_drive_id") or "")

    raw_fallbacks: list[str] = []
    if thumb_drive_id:
        raw_fallbacks.append(f"https://drive.google.com/thumbnail?id={thumb_drive_id}&sz=w960")
        raw_fallbacks.append(f"https://lh3.googleusercontent.com/d/{thumb_drive_id}=w960")
    raw_fallbacks.append(f"https://drive.google.com/thumbnail?id={drive_id}&sz=w960")
    raw_fallbacks.append(f"https://lh3.googleusercontent.com/d/{drive_id}=w960")
    fallbacks = [f"/api/img?u={quote(u, safe='')}" for u in raw_fallbacks]

    return {
        "id": vid,
        "source": "gdrive",
        "drive_id": drive_id,
        "folder_drive_id": folder_drive_id,
        "title": row["title"],
        "game": row.get("game") or "",
        "duration_s": int(row.get("duration_s") or 0),
        "started_at": row.get("started_at") or "",
        "size_label": row.get("size_label") or "",
        "note": row.get("note") or "",
        "stream_url": f"/api/vods/{q_vid}/stream",
        "download_url": f"/api/vods/{q_vid}/stream?download=1",
        "embed_url": f"https://drive.google.com/file/d/{drive_id}/preview",
        "view_url": (
            f"https://drive.google.com/drive/folders/{folder_drive_id}"
            if folder_drive_id
            else f"https://drive.google.com/file/d/{drive_id}/view"
        ),
        "thumb_url": f"/api/vods/{q_vid}/thumb",
        "thumb_fallbacks": fallbacks,
        "has_chat": bool(chat_drive_id),
        "has_transcript": bool(str(row.get("transcript_drive_id") or "").strip()),
        "has_video": True,
        "sort_key": row["sort_key"],
    }


def _local_folder_to_vod_entry(folder: Path, *, record_dir: Path | None = None) -> dict[str, Any] | None:
    """Читает `meta.json` локальной папки записи и строит элемент каталога VOD."""
    if not is_safe_vod_name(folder.name):
        return None
    if record_dir is not None:
        if not is_contained_dir(record_dir, folder):
            return None
    elif folder.is_symlink() or not folder.is_dir():
        return None
    meta_file = folder / "meta.json"
    if not is_contained_regular_file(folder, meta_file):
        return None
    try:
        raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw_meta, dict):
        return None

    raw_vfile = text(raw_meta.get("video_file"), 120) or "video.mp4"
    video_file = raw_vfile if is_safe_vod_name(raw_vfile) else "video.mp4"
    raw_tfile = text(raw_meta.get("thumb_file"), 120) or "thumb.jpg"
    thumb_file = raw_tfile if is_safe_vod_name(raw_tfile) else "thumb.jpg"
    q_id = quote(folder.name, safe="")
    return {
        "id": folder.name,
        "source": "local",
        "title": text(raw_meta.get("title"), 260) or folder.name,
        "game": text(raw_meta.get("game"), 120),
        "duration_s": max(0, safe_int(raw_meta.get("duration_s"), 0)),
        "started_at": text(raw_meta.get("started_at") or raw_meta.get("record_started_at"), 64),
        "size_label": text(raw_meta.get("size_label"), 40),
        "note": text(raw_meta.get("note"), 180),
        "video_file": video_file,
        "thumb_file": thumb_file,
        "has_chat": is_contained_regular_file(folder, folder / "chat.jsonl"),
        "has_transcript": any(
            is_contained_regular_file(folder, folder / fn) for fn in ("transcript.vtt", "subtitles.vtt")
        ),
        "has_video": (
            is_contained_regular_file(folder, folder / video_file)
            or (video_file != "video.mp4" and is_contained_regular_file(folder, folder / "video.mp4"))
        ),
        "has_thumb": (
            is_contained_regular_file(folder, folder / thumb_file)
            or (thumb_file != "thumb.jpg" and is_contained_regular_file(folder, folder / "thumb.jpg"))
        ),
        "thumb_url": f"/api/vods/{q_id}/thumb",
        "thumb_fallbacks": [],
        "chapters": parse_vod_chapters(raw_meta.get("chapters")),
        "sort_key": folder.name,
    }


class VodService:
    """Координирует каталог VOD, локальные метаданные, `vod_overrides` и операции с превью."""

    def __init__(
        self,
        vod_repository: VodRepositoryPort,
        *,
        kv_repo: VodOverridesPort,
        settings_provider: Callable[[], Settings],
        maybe_sync_fn: Callable[[bool], None] | None = None,
        traffic_recorder: VodTrafficRecorder | None = None,
        notifications: VodNotificationsPort | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._repo = vod_repository
        self._kv = kv_repo
        self._settings_provider = settings_provider
        self._maybe_sync_fn = maybe_sync_fn
        self._traffic_recorder = traffic_recorder
        self._notifications = notifications
        self._now_fn = now_fn
        self._catalog_lock = threading.Lock()
        self._local_catalog = {}
        self._local_catalog_stamp = None
        self._local_expiry = 0.0
        self._thumb_locks_guard = threading.Lock()
        self._thumb_locks: dict[str, threading.Lock] = {}

    # ---------- Идентификаторы, локальные папки и превью-блокировки ----------

    def is_safe_name(self, value: str) -> bool:
        return is_safe_vod_name(value)

    def vod_cache_stem(self, vod_id: str) -> str:
        return vod_cache_stem(vod_id)

    def find_local_vod(self, vod_id: str) -> Path | None:
        if not is_safe_vod_name(vod_id):
            return None
        record_dir = self._settings_provider().record_dir
        folder = record_dir / vod_id
        return folder if is_contained_dir(record_dir, folder) else None

    def resolve_video_file(self, folder: Path, filename: str = "video.mp4") -> Path | None:
        if not is_safe_vod_name(filename):
            return None
        record_dir = self._settings_provider().record_dir
        if not is_contained_dir(record_dir, folder):
            return None
        for cand_name in (filename, "video.mp4"):
            if not is_safe_vod_name(cand_name):
                continue
            cand = folder / cand_name
            if is_contained_regular_file(folder, cand) and is_contained_regular_file(record_dir, cand):
                return cand
        return None

    def read_local_meta(self, vod_id: str) -> dict[str, Any] | None:
        folder = self.find_local_vod(vod_id)
        if not folder:
            return None
        return _local_folder_to_vod_entry(folder, record_dir=self._settings_provider().record_dir)

    def get_thumb_lock(self, vod_id: str) -> threading.Lock:
        with self._thumb_locks_guard:
            if len(self._thumb_locks) > 512:
                for k in list(self._thumb_locks.keys())[:256]:
                    if not self._thumb_locks[k].locked():
                        self._thumb_locks.pop(k, None)
            lk = self._thumb_locks.get(vod_id)
            if lk is None:
                lk = threading.Lock()
                self._thumb_locks[vod_id] = lk
            return lk

    # ---------- Координация VodRepository ----------

    def get_drive_vod(self, vod_id: str) -> dict[str, Any] | None:
        if not is_safe_vod_name(vod_id):
            return None
        return self._repo.get_by_id(vod_id)

    def resolve_drive_id(self, vod_id: str) -> str | None:
        if not is_safe_vod_name(vod_id):
            return None
        return self._repo.get_drive_id(vod_id)

    def list_folder_indexed(self) -> dict[str, dict[str, Any]]:
        return self._repo.list_folder_indexed()

    def upsert_vod(self, row_data: dict[str, Any]) -> None:
        self._repo.upsert(row_data)

    def delete_vod(self, vod_id: str) -> bool:
        if not is_safe_vod_name(vod_id):
            return False
        return self._repo.delete_by_id(vod_id)

    def apply_sync_batch(
        self,
        prepared_rows: Sequence[dict[str, Any]],
        *,
        delete_ids: Sequence[str] = (),
    ) -> None:
        self._repo.apply_sync_batch(prepared_rows, delete_ids=delete_ids)

    # ---------- Каталог VOD и информация о конкретном VOD ----------

    def list_vods(self, *, force_sync: bool = False, include_hidden: bool = False) -> list[dict[str, Any]]:
        """Собирает каталог локальных и Drive VOD, применяет `vod_overrides` и сортирует по новизне."""
        if force_sync and self._maybe_sync_fn is not None:
            self._maybe_sync_fn(True)

        vods_by_id: dict[str, dict[str, Any]] = {}
        record_dir = self._settings_provider().record_dir
        if record_dir.is_dir() and not record_dir.is_symlink():
            with self._catalog_lock:
                stamp = (record_dir, record_dir.stat().st_mtime_ns)
                now = time.monotonic()
                if force_sync or self._local_catalog_stamp != stamp or now >= self._local_expiry:
                    fresh = {}
                    for folder in record_dir.iterdir():
                        entry = _local_folder_to_vod_entry(folder, record_dir=record_dir)
                        if entry is not None:
                            entry.pop("thumb_file", None)
                            fresh[entry["id"]] = entry
                    self._local_catalog = fresh
                    self._local_catalog_stamp = stamp
                    self._local_expiry = now + 5
                vods_by_id = {key: dict(item) for key, item in self._local_catalog.items()}

        for r in self._repo.list_all():
            vid = str(r["id"])
            if vid in vods_by_id:
                continue
            vods_by_id[vid] = _drive_row_to_vod_entry(r)

        overrides = self._kv.read_vod_overrides()
        final_vods: list[dict[str, Any]] = []
        for vid, entry in vods_by_id.items():
            ov = overrides.get(vid) if isinstance(overrides.get(vid), dict) else None
            resolved = _apply_vod_override(entry, ov, include_hidden=include_hidden)
            if resolved is not None:
                final_vods.append(resolved)

        if not force_sync and self._maybe_sync_fn is not None:
            self._maybe_sync_fn(False)
        return sorted(final_vods, key=lambda x: str(x.get("sort_key") or x.get("id") or ""), reverse=True)

    def get_vod(self, vod_id: str, *, include_hidden: bool = True) -> dict[str, Any] | None:
        """Возвращает подробную запись конкретного VOD с учётом `vod_overrides` или `None`."""
        if not is_safe_vod_name(vod_id):
            return None
        base_entry = self.read_local_meta(vod_id)
        if base_entry is not None:
            base_entry.pop("thumb_file", None)
        else:
            row = self._repo.get_by_id(vod_id)
            if row is None:
                return None
            base_entry = _drive_row_to_vod_entry(row)

        overrides = self._kv.read_vod_overrides()
        ov = overrides.get(vod_id) if isinstance(overrides.get(vod_id), dict) else None
        return _apply_vod_override(base_entry, ov, include_hidden=include_hidden)

    # ---------- Пользовательские правки VOD (vod_overrides в KVRepository) ----------

    def read_overrides(self) -> dict[str, dict[str, Any]]:
        return self._kv.read_vod_overrides()

    def override_vod(self, body: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
        """Атомарно применяет или сбрасывает пользовательские название, заметку и скрытие VOD."""
        vod_id = text(body.get("vod_id"), 160)
        if not is_safe_vod_name(vod_id):
            return 400, {"error": "invalid_vod_id"}, ""

        if body.get("reset"):
            self._kv.update_vod_overrides(lambda cur: {k: v for k, v in cur.items() if k != vod_id})
            return 200, {"ok": True, "vod_id": vod_id, "override": None}, f"Сброшены правки VOD {vod_id}"

        custom_title = text(body.get("custom_title"), 260)
        custom_note = text(body.get("custom_note"), 180)
        hidden = bool(body.get("hidden"))
        holder: dict[str, Any] = {"entry": None}

        def _mutate(overrides: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            if not custom_title and not custom_note and not hidden:
                overrides.pop(vod_id, None)
                holder["entry"] = None
            else:
                entry = {
                    "custom_title": custom_title,
                    "custom_note": custom_note,
                    "hidden": hidden,
                    "updated_at": int(self._now_fn()),
                }
                overrides[vod_id] = entry
                holder["entry"] = dict(entry)
            return overrides

        self._kv.update_vod_overrides(_mutate)
        detail = f"VOD {vod_id}: hidden={hidden}, note={bool(custom_note)}, title={bool(custom_title)}"
        return 200, {"ok": True, "vod_id": vod_id, "override": holder["entry"]}, detail

    def update_vod_override_fields(
        self,
        vod_id: str,
        *,
        custom_title: str | None = None,
        custom_note: str | None = None,
        hidden: bool | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        """Атомарно обновляет выбранные поля `vod_overrides` с сохранением остальных значений."""
        clean_id = text(vod_id, 160)
        if not is_safe_vod_name(clean_id):
            return 400, {"error": "invalid_vod_id"}, ""

        holder: dict[str, Any] = {"entry": None, "detail": ""}

        def _mutate(overrides: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            existing = overrides.get(clean_id) or {}
            next_title = text(existing.get("custom_title", "") if custom_title is None else custom_title, 260)
            next_note = text(existing.get("custom_note", "") if custom_note is None else custom_note, 180)
            next_hidden = bool(existing.get("hidden")) if hidden is None else bool(hidden)
            if not next_title and not next_note and not next_hidden:
                overrides.pop(clean_id, None)
                holder["entry"] = None
            else:
                entry = {
                    "custom_title": next_title,
                    "custom_note": next_note,
                    "hidden": next_hidden,
                    "updated_at": int(self._now_fn()),
                }
                overrides[clean_id] = entry
                holder["entry"] = dict(entry)
            holder["detail"] = f"VOD {clean_id}: hidden={next_hidden}, note={bool(next_note)}, title={bool(next_title)}"
            return overrides

        self._kv.update_vod_overrides(_mutate)
        return 200, {"ok": True, "vod_id": clean_id, "override": holder["entry"]}, holder["detail"]

    def set_vod_visibility(self, vod_id: str, *, hidden: bool) -> tuple[int, dict[str, Any], str]:
        """Скрывает или отображает VOD, не теряя пользовательские название и описание."""
        return self.update_vod_override_fields(vod_id, hidden=hidden)

    # ---------- Операции с превью и thumbnail overrides ----------

    def mark_thumb_source(self, vod_id: str, source: str | None) -> None:
        """Фиксирует происхождение локального `thumb.jpg` (`generated` / `uploaded`)."""
        setter = getattr(self._kv, "set_vod_thumb_source", None)
        if callable(setter):
            setter(vod_id, source)

    def get_thumb_source(self, vod_id: str) -> str:
        """Возвращает сохранённый источник локального `thumb.jpg` (`generated`, `uploaded` или `""`)."""
        getter = getattr(self._kv, "get_vod_thumb_sources", None)
        if not callable(getter):
            return ""
        sources = getter()
        return str(sources.get(vod_id) or "")

    def _read_local_meta_thumb_file(self, folder: Path) -> str:
        meta_file = folder / "meta.json"
        if not is_contained_regular_file(folder, meta_file, min_bytes=2, max_bytes=1024 * 1024):
            return ""
        try:
            loaded = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            return ""
        if not isinstance(loaded, dict):
            return ""
        raw_t = text(loaded.get("thumb_file"), 120)
        return raw_t if is_safe_vod_name(raw_t) else ""

    def resolve_thumb_cache_path(self, vod_id: str) -> Path:
        return self._settings_provider().thumb_cache_dir / f"{vod_cache_stem(vod_id)}.jpg"

    def resolve_legacy_thumb_cache_path(self, vod_id: str) -> Path:
        return self._settings_provider().thumb_cache_dir / f"thumb_{vod_cache_stem(vod_id)}.jpg"

    def has_cached_thumb(self, vod_id: str) -> bool:
        thumb_dir = self._settings_provider().thumb_cache_dir
        return is_contained_regular_file(thumb_dir, self.resolve_thumb_cache_path(vod_id)) or is_contained_regular_file(
            thumb_dir, self.resolve_legacy_thumb_cache_path(vod_id)
        )

    def _resolve_thumb_upload_target_and_base(self, vod_id: str) -> tuple[Path, Path, bool] | None:
        """Возвращает `(dest, allowed_base, is_local)` или `None`, проверяя symlink-выходы."""
        if not is_safe_vod_name(vod_id):
            return None
        settings = self._settings_provider()
        folder = self.find_local_vod(vod_id)
        if folder is not None:
            dest = folder / "thumb.jpg"
            if not is_contained_write_target(settings.record_dir, dest):
                return None
            return dest, settings.record_dir, True
        if self.resolve_drive_id(vod_id):
            dest = self.resolve_thumb_cache_path(vod_id)
            if not is_contained_write_target(settings.thumb_cache_dir, dest):
                return None
            return dest, settings.thumb_cache_dir, False
        return None

    def resolve_thumb_upload_target(self, vod_id: str) -> Path | None:
        """Возвращает безопасный путь сохранения превью (локальная папка или кэш Drive VOD) либо `None`."""
        resolved = self._resolve_thumb_upload_target_and_base(vod_id)
        return resolved[0] if resolved is not None else None

    def save_client_thumb(
        self,
        vod_id: str,
        raw: bytes,
        *,
        force_override: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Проверяет JPEG, containment без symlink и атомарно сохраняет клиентское превью VOD."""
        target_info = self._resolve_thumb_upload_target_and_base(vod_id)
        if target_info is None:
            return 404, {"error": "not found"}
        dest, allowed_base, is_local = target_info
        if not force_override and is_contained_regular_file(allowed_base, dest, min_bytes=1025):
            return 200, {"cached": True, "already": True}
        if len(raw) < 1024 or len(raw) > 524288:
            return 400, {"error": "invalid_size"}
        if raw[:3] != b"\xff\xd8\xff" or raw[-2:] != b"\xff\xd9":
            return 400, {"error": "invalid_jpeg"}
        with self.get_thumb_lock(vod_id):
            target_after_lock = self._resolve_thumb_upload_target_and_base(vod_id)
            if target_after_lock is None:
                return 404, {"error": "not found"}
            dest_locked, base_locked, _ = target_after_lock
            if not force_override and is_contained_regular_file(base_locked, dest_locked, min_bytes=1025):
                return 200, {"cached": True, "already": True}
            if not atomic_write_jpeg(dest_locked, raw):
                return 404, {"error": "not found"}
            if is_local:
                self._local_expiry = 0.0
                self.mark_thumb_source(vod_id, "uploaded")
        return 200, {"cached": True}

    def _reset_single_local_generated_thumb(self, vod_id: str, record_dir: Path) -> int:
        folder = self.find_local_vod(vod_id)
        if folder is None:
            return 0
        # Пользовательская обложка thumb_file в meta.json или загруженная обложка сохраняется.
        custom_thumb_name = self._read_local_meta_thumb_file(folder)
        if custom_thumb_name and custom_thumb_name != "thumb.jpg":
            return 0
        if self.get_thumb_source(vod_id) != "generated":
            return 0
        thumb_path = folder / "thumb.jpg"
        if not (is_contained_regular_file(folder, thumb_path) and is_contained_regular_file(record_dir, thumb_path)):
            return 0
        try:
            thumb_path.unlink()
            self._local_expiry = 0.0
            self.mark_thumb_source(vod_id, None)
            return 1
        except OSError:
            return 0

    def reset_vod_thumbs(self, raw_vod_id: Any) -> tuple[int, dict[str, Any], str]:
        """Сбрасывает кэш и локально сгенерированные миниатюры, сохраняя пользовательские обложки."""
        settings = self._settings_provider()
        thumb_dir = settings.thumb_cache_dir
        record_dir = settings.record_dir
        target = text(raw_vod_id, 160)
        removed = 0
        if target == "all":
            if thumb_dir.is_dir() and not thumb_dir.is_symlink():
                for p in thumb_dir.glob("*.jpg"):
                    if not p.name.startswith(".") and is_contained_regular_file(thumb_dir, p):
                        try:
                            p.unlink()
                            removed += 1
                        except OSError:
                            pass
            getter = getattr(self._kv, "get_vod_thumb_sources", None)
            if callable(getter):
                for vid, src in list(getter().items()):
                    if src == "generated" and is_safe_vod_name(vid):
                        removed += self._reset_single_local_generated_thumb(vid, record_dir)
            return 200, {"ok": True, "removed": removed}, f"Сброшены все превью ({removed} шт.)"

        if not is_safe_vod_name(target):
            return 400, {"error": "invalid_vod_id"}, ""
        for cand in (self.resolve_thumb_cache_path(target), self.resolve_legacy_thumb_cache_path(target)):
            if is_contained_regular_file(thumb_dir, cand):
                try:
                    cand.unlink()
                    removed += 1
                except OSError:
                    pass
        removed += self._reset_single_local_generated_thumb(target, record_dir)
        return 200, {"ok": True, "removed": removed}, f"Сброшено превью {target}"

    # ---------- Аналитика и уведомления ----------

    def record_stream_traffic(self, vod_id: str, byte_count: int) -> None:
        if self._traffic_recorder is not None:
            self._traffic_recorder(vod_id, byte_count)

    def notify_alert(self, kind: str, message: str, *, cooldown_s: float = 3600.0) -> bool:
        if self._notifications is None:
            return False
        return bool(self._notifications.maybe_send_alert(kind, message, cooldown_s=cooldown_s))
