"""Сервис резервного копирования: серверные ZIP-бэкапы, JSON экспорт/импорт и безопасная проверка архивов."""

from __future__ import annotations

import contextlib
import io
import json
import os
import posixpath
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import requests

from krafen_app.config import DEFAULT_PROFILE, LIST_SPECS, MSK_TZ
from krafen_app.repositories.db import verify_sqlite_file
from krafen_app.security.url_safety import text

CODE_PREFIXES = ("danonsha/", "krafen_app/", "recorder/", "tests/", "images/")
BACKUP_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".cache",
    ".local",
    "etc",
    "vods",
    "brain",
    "scratch",
}
BACKUP_SKIP_NAMES = {
    "ipinfo_lite.mmdb",
    "server.pid",
    "recorder.pid",
    "server.log",
    "server.log.old",
    "recorder.log",
    "rclone.conf",
}
SAFE_DATA_PREFIXES = ("data/vod_chats/", "data/vod_thumbs/", "data/img_cache/")
SAFE_DATA_EXACT = {"data/krafen.db", "data/analytics.db", "data/seed.sql"}


class BackupValidationError(ValueError):
    """Ошибка проверки безопасности или целостности ZIP-архива резервной копии."""


class CollectionsBackupPort(Protocol):
    def read_list(self, name: str, *, use_cache: bool = True, owner: str = DEFAULT_PROFILE) -> dict[str, Any]: ...
    def restore_backup(
        self,
        raw_collections: dict[str, Any],
        owner: str = DEFAULT_PROFILE,
    ) -> tuple[bool, str | None, dict[str, int]]: ...


class KVPort(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any) -> None: ...
    def read_vod_overrides(self) -> dict[str, dict[str, Any]]: ...
    def write_vod_overrides(self, overrides: dict[str, dict[str, Any]]) -> None: ...


def is_secret_backup_file(rel: str, fname: str) -> bool:
    low = fname.lower()
    if low == ".env" or (low.startswith(".env.") and low != ".env.example"):
        return True
    if low.startswith(".tg_session") or ".tg_session" in rel.lower():
        return True
    if low in {"auth.db", "auth.db-wal", "auth.db-shm"} or rel.startswith("data/auth.db"):
        return True
    if low.endswith((".key", ".pem", ".pyc", ".pyo", ".exe")):
        return True
    return False


def is_allowed_archive_member(rel: str) -> bool:
    """Проверяет допустимость нормализованного относительного пути из ZIP-архива."""
    if not rel or rel.endswith("/") or "\\" in rel or "\x00" in rel:
        return False
    if rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":" and rel[0].isalpha()):
        return False
    norm = posixpath.normpath(rel)
    if norm in {".", ".."} or norm.startswith("../") or "/../" in norm or norm != rel.lstrip("./"):
        return False
    parts = norm.split("/")
    if any(p in BACKUP_SKIP_DIRS or p in {"", ".", ".."} for p in parts):
        return False
    fname = parts[-1]
    if fname in BACKUP_SKIP_NAMES or is_secret_backup_file(norm, fname):
        return False
    if norm.startswith("data/"):
        return norm in SAFE_DATA_EXACT or norm.startswith(SAFE_DATA_PREFIXES)
    return "/" not in norm or norm.startswith(CODE_PREFIXES)


def next_msk_midnight(now_msk: datetime | None = None) -> datetime:
    cur = now_msk or datetime.now(MSK_TZ)
    return (cur + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)


class BackupService:
    """Формирует и проверяет серверные и JSON резервные копии без потери и порчи данных."""

    def __init__(
        self,
        *,
        root_dir: Path | Callable[[], Path],
        db_path_provider: Path | Callable[[], Path],
        analytics_db_path_provider: Path | Callable[[], Path],
        img_cache_dir_provider: Path | Callable[[], Path],
        collections_service: CollectionsBackupPort,
        kv_repo: KVPort,
        list_specs: dict[str, dict[str, Any]] = LIST_SPECS,
        safe_name_fn: Callable[[str], bool] | None = None,
        tg_bot_token_provider: Callable[[], str] = lambda: "",
        tg_chat_id_provider: Callable[[], str] = lambda: "",
        tg_backup_daily_provider: Callable[[], bool] = lambda: False,
        audit_log_fn: Callable[[Any, str, str, str], None] | None = None,
        http_post: Callable[..., Any] = requests.post,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._root_dir = root_dir
        self._db_path_provider = db_path_provider
        self._analytics_db_path_provider = analytics_db_path_provider
        self._img_cache_dir_provider = img_cache_dir_provider
        self._collections = collections_service
        self._kv = kv_repo
        self._list_specs = list_specs
        self._safe_name_fn = safe_name_fn
        self._tg_bot_token_provider = tg_bot_token_provider
        self._tg_chat_id_provider = tg_chat_id_provider
        self._tg_backup_daily_provider = tg_backup_daily_provider
        self._audit_log_fn = audit_log_fn
        self._http_post = http_post
        self._now_fn = now_fn

        self._scheduler_lock = threading.Lock()
        self._scheduler_started = False

    def _root(self) -> Path:
        return self._root_dir() if callable(self._root_dir) else self._root_dir

    def _db_path(self) -> Path:
        return self._db_path_provider() if callable(self._db_path_provider) else self._db_path_provider

    def _analytics_db_path(self) -> Path:
        return (
            self._analytics_db_path_provider()
            if callable(self._analytics_db_path_provider)
            else self._analytics_db_path_provider
        )

    def _img_cache_dir(self) -> Path:
        return self._img_cache_dir_provider() if callable(self._img_cache_dir_provider) else self._img_cache_dir_provider

    def build_full_server_backup_zip(self) -> bytes:
        """Формирует полный ZIP-бэкап сервера без секретов и пользовательских кэшей окружения."""
        root = self._root()
        db_path = self._db_path()
        analytics_db_path = self._analytics_db_path()
        img_cache_dir = self._img_cache_dir()

        buf = io.BytesIO()
        max_zip_raw = 42 * 1024 * 1024
        added_raw = 0

        def _add_path(zf: zipfile.ZipFile, src: Path, arc: str, limit: int = max_zip_raw) -> None:
            nonlocal added_raw
            if not src.is_file():
                return
            with contextlib.suppress(OSError):
                sz = src.stat().st_size
                if sz > 30 * 1024 * 1024 or added_raw + sz > limit:
                    return
                zf.write(src, arcname=arc)
                added_raw += sz

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                seen_arcs: set[str] = set()
                root_and_code_files: list[tuple[str, Path]] = []
                vod_cache_files: list[tuple[str, Path]] = []
                for fpath in sorted(root.rglob("*")):
                    if not fpath.is_file():
                        continue
                    try:
                        rel = fpath.relative_to(root).as_posix()
                    except ValueError:
                        continue
                    parts = rel.split("/")
                    if any(p in BACKUP_SKIP_DIRS for p in parts):
                        continue
                    fname = parts[-1]
                    if fname in BACKUP_SKIP_NAMES or is_secret_backup_file(rel, fname):
                        continue
                    if rel.startswith("data/"):
                        if rel.startswith(("data/krafen.db", "data/auth.db", "data/analytics.db", "data/img_cache/")) or ".db-" in fname:
                            continue
                        if rel == "data/seed.sql":
                            root_and_code_files.append((rel, fpath))
                        elif rel.startswith(("data/vod_chats/", "data/vod_thumbs/")):
                            vod_cache_files.append((rel, fpath))
                    elif "/" not in rel or rel.startswith(CODE_PREFIXES):
                        root_and_code_files.append((rel, fpath))

                for rel, fpath in root_and_code_files:
                    if rel not in seen_arcs:
                        _add_path(zf, fpath, rel, max_zip_raw)
                        seen_arcs.add(rel)

                for src_db in (db_path, analytics_db_path):
                    if not src_db.is_file():
                        continue
                    dst_db = tmp_root / src_db.name
                    try:
                        with (
                            contextlib.closing(sqlite3.connect(src_db, timeout=15)) as sconn,
                            contextlib.closing(sqlite3.connect(dst_db)) as dconn,
                        ):
                            sconn.backup(dconn)
                        arc = f"data/{src_db.name}"
                        if arc not in seen_arcs:
                            _add_path(zf, dst_db, arc, max_zip_raw)
                            seen_arcs.add(arc)
                    except Exception:
                        continue

                for rel, fpath in vod_cache_files:
                    if rel not in seen_arcs:
                        _add_path(zf, fpath, rel, max_zip_raw)
                        seen_arcs.add(rel)
                if img_cache_dir.is_dir():
                    for img_f in sorted(img_cache_dir.iterdir()):
                        arc = f"data/img_cache/{img_f.name}"
                        if arc not in seen_arcs:
                            _add_path(zf, img_f, arc, max_zip_raw)
                            seen_arcs.add(arc)
        return buf.getvalue()

    def validate_backup_zip(
        self,
        zip_bytes: bytes,
        *,
        max_files: int = 5000,
        max_uncompressed_bytes: int = 128 * 1024 * 1024,
    ) -> list[str]:
        """Проверяет ZIP на Zip Slip, симлинки, секретные файлы, zip-бомбы и целостность."""
        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except Exception as exc:
            raise BackupValidationError("invalid_zip") from exc

        with zf:
            infos = zf.infolist()
            if not infos:
                raise BackupValidationError("empty_zip")
            if len(infos) > max_files:
                raise BackupValidationError("too_many_entries")

            total_uncompressed = 0
            entries: list[str] = []
            for info in infos:
                if info.is_dir():
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise BackupValidationError(f"symlink_forbidden:{info.filename}")
                if not is_allowed_archive_member(info.filename):
                    raise BackupValidationError(f"disallowed_path:{info.filename}")
                if info.file_size > 48 * 1024 * 1024:
                    raise BackupValidationError(f"entry_too_large:{info.filename}")
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > max_uncompressed_bytes:
                    raise BackupValidationError("archive_too_large")
                entries.append(info.filename)

            bad_member = zf.testzip()
            if bad_member is not None:
                raise BackupValidationError(f"corrupt_entry:{bad_member}")
            return entries

    def restore_from_zip(
        self,
        zip_bytes: bytes,
        *,
        target_root: Path,
        allowed_prefixes: tuple[str, ...] | None = None,
    ) -> list[str]:
        """Безопасно проверяет и распаковывает ZIP во временную папку перед заменой файлов."""
        entries = self.validate_backup_zip(zip_bytes)
        root_resolved = target_root.resolve()
        staged_files: list[tuple[Path, Path]] = []

        with tempfile.TemporaryDirectory() as tmpdir:
            stage_root = Path(tmpdir) / "stage"
            stage_root.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                for rel in entries:
                    if allowed_prefixes is not None and not rel.startswith(allowed_prefixes):
                        continue
                    dest = (root_resolved / rel).resolve()
                    if not dest.is_relative_to(root_resolved):
                        raise BackupValidationError(f"path_escape:{rel}")
                    staged = (stage_root / rel).resolve()
                    if not staged.is_relative_to(stage_root.resolve()):
                        raise BackupValidationError(f"stage_escape:{rel}")
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(rel, "r") as src_fh, staged.open("wb") as dst_fh:
                        shutil.copyfileobj(src_fh, dst_fh)
                    if rel in {"data/krafen.db", "data/analytics.db"} and not verify_sqlite_file(staged):
                        raise BackupValidationError(f"corrupt_sqlite:{rel}")
                    staged_files.append((staged, dest))

            for staged, dest in staged_files:
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp_dest = dest.with_name(f".restore_tmp_{os.getpid()}_{dest.name}")
                shutil.copy2(staged, tmp_dest)
                os.replace(tmp_dest, dest)
                if dest.name in {"krafen.db", "analytics.db"}:
                    for suffix in ("-wal", "-shm"):
                        side = Path(str(dest) + suffix)
                        if side.exists():
                            with contextlib.suppress(OSError):
                                side.unlink()

        return [str(dest.relative_to(root_resolved).as_posix()) for _, dest in staged_files]

    def send_telegram_backup_zip(self) -> tuple[bool, str]:
        token = self._tg_bot_token_provider()
        chat_id = self._tg_chat_id_provider()
        if not token or not chat_id:
            return False, "telegram_not_configured"
        zip_bytes = self.build_full_server_backup_zip()
        if not zip_bytes:
            return False, "empty_backup"
        if len(zip_bytes) > 49 * 1024 * 1024:
            print(f"[backup] размер ZIP ({len(zip_bytes)} байт) превышает лимит Telegram 50 МБ", flush=True)
            return False, "backup_too_large"
        now_msk = datetime.now(MSK_TZ)
        stamp = now_msk.strftime("%Y-%m-%d_%H-%M")
        filename = f"krafen-server-backup-{stamp}-msk.zip"
        size_kb = max(1, len(zip_bytes) // 1024)
        try:
            res = self._http_post(
                f"https://api.telegram.org/bot{token}/sendDocument",
                data={
                    "chat_id": chat_id,
                    "caption": f"[krafen.me] Полный бэкап сервера ({stamp} МСК · {size_kb} КБ)",
                },
                files={"document": (filename, zip_bytes, "application/zip")},
                timeout=30,
            )
            if res.ok:
                self._kv.set("last_tg_backup_ts", self._now_fn())
                return True, filename
            return False, f"http_{res.status_code}"
        except Exception:
            return False, "request_failed"

    def start_daily_tg_backup_scheduler(self) -> None:
        with self._scheduler_lock:
            if self._scheduler_started:
                return
            self._scheduler_started = True

        def _worker() -> None:
            while True:
                try:
                    now_msk = datetime.now(MSK_TZ)
                    target_msk = next_msk_midnight(now_msk)
                    while True:
                        rem = (target_msk - datetime.now(MSK_TZ)).total_seconds()
                        if rem <= 0:
                            break
                        time.sleep(min(30.0, rem))
                    if self._tg_backup_daily_provider() and self._tg_bot_token_provider() and self._tg_chat_id_provider():
                        today_key = target_msk.strftime("%Y-%m-%d")
                        if self._kv.get("last_tg_backup_msk_day") != today_key:
                            ok, detail = self.send_telegram_backup_zip()
                            if ok:
                                self._kv.set("last_tg_backup_msk_day", today_key)
                            if self._audit_log_fn is not None:
                                self._audit_log_fn(
                                    None,
                                    "tg_backup",
                                    "ok" if ok else "error",
                                    f"Плановый (00:00 МСК): {detail}",
                                )
                except Exception as exc:
                    print(f"[backup] ошибка планировщика: {type(exc).__name__}", flush=True)
                    time.sleep(60)

        threading.Thread(target=_worker, name="daily-msk-tg-backup", daemon=True).start()

    def export_collections_backup(self, profile: str) -> tuple[str, bytes]:
        """Экспортирует коллекции профиля (и vod_overrides для основного профиля) в JSON."""
        now = self._now_fn()
        snapshot: dict[str, Any] = {
            "schema": "krafen-backup-v1",
            "exported_at": int(now),
            "exported_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "collections": {
                name: self._collections.read_list(name, use_cache=False, owner=profile)
                for name in self._list_specs
            },
        }
        if profile == DEFAULT_PROFILE:
            snapshot["vod_overrides"] = self._kv.read_vod_overrides()
        raw = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
        fname = f"krafen-backup-{time.strftime('%Y-%m-%d', time.localtime(now))}.json"
        return fname, raw

    def import_collections_backup(self, body: dict[str, Any], profile: str) -> tuple[int, dict[str, Any], str]:
        """Валидирует и атомарно импортирует JSON-резервную копию коллекций."""
        cols = body.get("collections")
        if not isinstance(cols, dict):
            return 400, {"error": "invalid_backup_format"}, ""

        try:
            ok, bad_col, restored_counts = self._collections.restore_backup(cols, owner=profile)
        except Exception:
            return 500, {"error": "restore_failed"}, ""

        if not ok:
            return 400, {"error": "invalid_items", "collection": bad_col}, ""

        now_i = int(self._now_fn())
        raw_overrides = body.get("vod_overrides")
        if profile == DEFAULT_PROFILE and isinstance(raw_overrides, dict):
            safe_ov: dict[str, dict[str, Any]] = {}
            for k, v in list(raw_overrides.items())[:500]:
                vid = text(k, 160)
                if (self._safe_name_fn is None or self._safe_name_fn(vid)) and isinstance(v, dict):
                    safe_ov[vid] = {
                        "custom_title": text(v.get("custom_title"), 260),
                        "custom_note": text(v.get("custom_note"), 180),
                        "hidden": bool(v.get("hidden")),
                        "updated_at": now_i,
                    }
            self._kv.write_vod_overrides(safe_ov)

        summary_str = ", ".join(f"{k}:{v}" for k, v in restored_counts.items()) or "пусто"
        return 200, {"ok": True, "restored": restored_counts}, summary_str
