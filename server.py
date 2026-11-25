#!/usr/bin/env python3
"""
Сервер сайта Krafen и архива стримов danonsha (FastAPI + SQLite).

Полностью заменяет Cloudflare Workers и Workers KV:
  - раздаёт HTML/CSS/JS и медиа-ассеты с чистыми URL (/watchlist, /setup и т.д.);
  - хранит коллекции (watchlist, gamelist, setup, wishlist) и OAuth-токены в SQLite (data/krafen.db)
    с автоматической миграцией существующих JSON-файлов;
  - реализует защищённую админ-сессию (HMAC SHA-256 cookie) и версионирование списков (revision);
  - проксирует и кэширует Twitch Helix, Discord Invite, Spotify, Last.fm, TMDB, Shikimori и IGDB;
  - раздаёт VOD-архив с поддержкой HTTP Range и чата записи;
  - при RECORDER=1 запускает фоновый процесс автозаписи recorder/recorder.py.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import html
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import requests
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

import krafen_app.config as config
from krafen_app.core.cache import ApiCache
from krafen_app.core.notifications import NotificationService
from krafen_app.integrations.geoip import COUNTRY_LABELS as _COUNTRY_LABELS
from krafen_app.integrations.geoip import GeoIPService
from krafen_app.repositories import collections_repository as _col_repo_mod
from krafen_app.repositories.analytics_repository import AnalyticsRepository
from krafen_app.repositories.auth_repository import AuthRepository
from krafen_app.repositories.collections_repository import CollectionsRepository
from krafen_app.repositories.db import analytics_db_lock as _analytics_db_lock
from krafen_app.repositories.db import db_lock as _db_lock
from krafen_app.repositories.db import sqlite_connect
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.repositories.suggestions_repository import SuggestionsRepository
from krafen_app.routes.admin import create_admin_router
from krafen_app.routes.analytics import create_analytics_router, handle_http_telemetry
from krafen_app.routes.collections import create_collections_router
from krafen_app.security import csrf as _csrf_mod
from krafen_app.security import url_safety as _url_safety_mod
from krafen_app.security.csrf import SecurityContext, security_headers
from krafen_app.security.rate_limit import RateLimiter
from krafen_app.security.sessions import SessionManager, b64url, constant_time_equal
from krafen_app.security.url_safety import clean_url, text
from krafen_app.services import admin_service as _admin_svc_mod
from krafen_app.services import analytics_service as _analytics_svc_mod
from krafen_app.services import backup_service as _backup_svc_mod
from krafen_app.services import collections_service as _col_svc_mod
from krafen_app.services import list_import_service as _list_import_mod
from krafen_app.services.admin_service import AdminService
from krafen_app.services.analytics_service import AnalyticsService, VodTrafficRecorder
from krafen_app.services.backup_service import BackupService
from krafen_app.services.collections_service import CollectionsService
from krafen_app.services.list_import_service import ListImportService
from krafen_app.services.suggestions_service import SuggestionsService
from krafen_app.services.wrapped_service import WrappedService

try:
    from cryptography.hazmat.primitives import serialization as _crypto_ser
    from py_vapid import Vapid as _VapidCls
    from pywebpush import WebPushException as _WebPushError
    from pywebpush import webpush as _send_webpush

    _WEBPUSH_AVAILABLE = True
except Exception:
    _crypto_ser = None
    _VapidCls = None
    _WebPushError = Exception
    _send_webpush = None
    _WEBPUSH_AVAILABLE = False

try:
    from PIL import Image as _PILImage
    from PIL import ImageDraw as _PILDraw
    from PIL import ImageFilter as _PILFilter
    from PIL import ImageFont as _PILFont
    from PIL import ImageOps as _PILOps

    _PIL_AVAILABLE = True
except Exception:
    _PILImage = _PILDraw = _PILFilter = _PILFont = _PILOps = None
    _PIL_AVAILABLE = False

ROOT = config.ROOT
ENV_FILE_PATH = config.ENV_FILE_PATH
load_dotenv = config.load_dotenv
MSK_TZ = config.MSK_TZ
DEFAULT_PROFILE = config.DEFAULT_PROFILE
PROFILES = config.PROFILES

_SETTINGS: config.Settings = config.load_settings(ROOT, ENV_FILE_PATH)
_DOTENV_VALUES: dict[str, str] = {}
DATA_DIR: Path = _SETTINGS.data_dir
DB_PATH: Path = _SETTINGS.db_path
AUTH_DB_PATH: Path = _SETTINGS.auth_db_path
ANALYTICS_DB_PATH: Path = _SETTINGS.analytics_db_path
HEADLESS_LOG_PATH: Path = _SETTINGS.headless_log_path
SEED_SQL_PATH: Path = _SETTINGS.seed_sql_path
_SERVER_STARTED_AT = time.time()
THUMB_CACHE_DIR: Path = _SETTINGS.thumb_cache_dir
CHAT_CACHE_DIR: Path = _SETTINGS.chat_cache_dir
IMG_CACHE_DIR: Path = _SETTINGS.img_cache_dir
RECORD_DIR: Path = _SETTINGS.record_dir
PORT: int = _SETTINGS.port
HOST: str = _SETTINGS.host
PUBLIC_ORIGIN: str = _SETTINGS.public_origin
ADMIN_PASSWORD: str = _SETTINGS.admin_password
_ADMIN_PASSWORD_IS_PLACEHOLDER: bool = _SETTINGS.admin_password_is_placeholder
SECURE_COOKIES_MODE: str = _SETTINGS.secure_cookies_mode
TRUST_PROXY_MODE: str = _SETTINGS.trust_proxy_mode
TWITCH_CHANNEL: str = _SETTINGS.twitch_channel
RECORDER_CHANNEL: str = _SETTINGS.recorder_channel
VAPID_SUBJECT: str = _SETTINGS.vapid_subject
TWITCH_CLIENT_ID: str = _SETTINGS.twitch_client_id
TWITCH_CLIENT_SECRET: str = _SETTINGS.twitch_client_secret
IGDB_CLIENT_ID: str = _SETTINGS.igdb_client_id
IGDB_CLIENT_SECRET: str = _SETTINGS.igdb_client_secret
IGDB_ACCESS_TOKEN: str = _SETTINGS.igdb_access_token
LASTFM_API_KEY: str = _SETTINGS.lastfm_api_key
LASTFM_USER: str = _SETTINGS.lastfm_user
TMDB_ACCESS_TOKEN: str = _SETTINGS.tmdb_access_token
TMDB_API_KEY: str = _SETTINGS.tmdb_api_key
SPOTIFY_CLIENT_ID: str = _SETTINGS.spotify_client_id
SPOTIFY_CLIENT_SECRET: str = _SETTINGS.spotify_client_secret
DISCORD_INVITE_CODE: str = _SETTINGS.discord_invite_code
GDRIVE_FOLDER_ID: str = _SETTINGS.gdrive_folder_id
GDRIVE_API_KEY: str = _SETTINGS.gdrive_api_key
TELEGRAM_BOT_TOKEN: str = _SETTINGS.telegram_bot_token
TELEGRAM_ADMIN_CHAT_ID: str = _SETTINGS.telegram_admin_chat_id
ALERT_MIN_FREE_GB: float = _SETTINGS.alert_min_free_gb
RECORDER_TOKEN: str = _SETTINGS.recorder_token
TG_BACKUP_DAILY: bool = _SETTINGS.tg_backup_daily
ALLOW_E2B_PREVIEW: bool = _SETTINGS.allow_e2b_preview
AUTO_UPDATE_MODE: str = _SETTINGS.auto_update_mode
AUTO_UPDATE_REPO: str = _SETTINGS.auto_update_repo
AUTO_UPDATE_BRANCH: str = _SETTINGS.auto_update_branch
AUTO_UPDATE_INTERVAL: int = _SETTINGS.auto_update_interval
UPDATE_SHA_PATH: Path = _SETTINGS.update_sha_path
PID_FILE_PATH: Path = _SETTINGS.pid_file_path
_UPDATE_LOCK = threading.Lock()
SESSION_COOKIE: str = _SETTINGS.session_cookie
SPOTIFY_STATE_COOKIE: str = _SETTINGS.spotify_state_cookie
SESSION_TTL_SECONDS: int = _SETTINGS.session_ttl_seconds
SESSION_RENEW_AFTER_SECONDS: int = _SETTINGS.session_renew_after_seconds
PROFILE_PASSWORDS: dict[str, str] = dict(_SETTINGS.profile_passwords)
IPINFO_TOKEN: str = _SETTINGS.ipinfo_token
IPINFO_DB_PATH: Path = _SETTINGS.ipinfo_db_path
SECRET_KEY: str = ""


def _apply_settings(settings: config.Settings) -> None:
    global _SETTINGS, _DOTENV_VALUES
    global DATA_DIR, DB_PATH, AUTH_DB_PATH, ANALYTICS_DB_PATH, HEADLESS_LOG_PATH, SEED_SQL_PATH
    global THUMB_CACHE_DIR, CHAT_CACHE_DIR, IMG_CACHE_DIR, RECORD_DIR
    global PORT, HOST, PUBLIC_ORIGIN, ADMIN_PASSWORD, _ADMIN_PASSWORD_IS_PLACEHOLDER
    global SECURE_COOKIES_MODE, TRUST_PROXY_MODE
    global TWITCH_CHANNEL, RECORDER_CHANNEL, VAPID_SUBJECT
    global TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET, IGDB_CLIENT_ID, IGDB_CLIENT_SECRET, IGDB_ACCESS_TOKEN
    global LASTFM_API_KEY, LASTFM_USER, TMDB_ACCESS_TOKEN, TMDB_API_KEY
    global SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, DISCORD_INVITE_CODE
    global GDRIVE_FOLDER_ID, GDRIVE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_CHAT_ID
    global ALERT_MIN_FREE_GB, RECORDER_TOKEN, TG_BACKUP_DAILY, ALLOW_E2B_PREVIEW
    global AUTO_UPDATE_MODE, AUTO_UPDATE_REPO, AUTO_UPDATE_BRANCH, AUTO_UPDATE_INTERVAL
    global UPDATE_SHA_PATH, PID_FILE_PATH
    global SESSION_COOKIE, SPOTIFY_STATE_COOKIE, SESSION_TTL_SECONDS, SESSION_RENEW_AFTER_SECONDS
    global PROFILE_PASSWORDS, IPINFO_TOKEN, IPINFO_DB_PATH

    _SETTINGS = settings
    _DOTENV_VALUES = dict(settings.dotenv_values)
    DATA_DIR = settings.data_dir
    DB_PATH = settings.db_path
    AUTH_DB_PATH = settings.auth_db_path
    ANALYTICS_DB_PATH = settings.analytics_db_path
    HEADLESS_LOG_PATH = settings.headless_log_path
    SEED_SQL_PATH = settings.seed_sql_path
    THUMB_CACHE_DIR = settings.thumb_cache_dir
    CHAT_CACHE_DIR = settings.chat_cache_dir
    IMG_CACHE_DIR = settings.img_cache_dir
    RECORD_DIR = settings.record_dir
    PORT = settings.port
    HOST = settings.host
    PUBLIC_ORIGIN = settings.public_origin
    ADMIN_PASSWORD = settings.admin_password
    _ADMIN_PASSWORD_IS_PLACEHOLDER = settings.admin_password_is_placeholder
    SECURE_COOKIES_MODE = settings.secure_cookies_mode
    TRUST_PROXY_MODE = settings.trust_proxy_mode
    TWITCH_CHANNEL = settings.twitch_channel
    RECORDER_CHANNEL = settings.recorder_channel
    VAPID_SUBJECT = settings.vapid_subject
    TWITCH_CLIENT_ID = settings.twitch_client_id
    TWITCH_CLIENT_SECRET = settings.twitch_client_secret
    IGDB_CLIENT_ID = settings.igdb_client_id
    IGDB_CLIENT_SECRET = settings.igdb_client_secret
    IGDB_ACCESS_TOKEN = settings.igdb_access_token
    LASTFM_API_KEY = settings.lastfm_api_key
    LASTFM_USER = settings.lastfm_user
    TMDB_ACCESS_TOKEN = settings.tmdb_access_token
    TMDB_API_KEY = settings.tmdb_api_key
    SPOTIFY_CLIENT_ID = settings.spotify_client_id
    SPOTIFY_CLIENT_SECRET = settings.spotify_client_secret
    DISCORD_INVITE_CODE = settings.discord_invite_code
    GDRIVE_FOLDER_ID = settings.gdrive_folder_id
    GDRIVE_API_KEY = settings.gdrive_api_key
    TELEGRAM_BOT_TOKEN = settings.telegram_bot_token
    TELEGRAM_ADMIN_CHAT_ID = settings.telegram_admin_chat_id
    ALERT_MIN_FREE_GB = settings.alert_min_free_gb
    RECORDER_TOKEN = settings.recorder_token
    TG_BACKUP_DAILY = settings.tg_backup_daily
    ALLOW_E2B_PREVIEW = settings.allow_e2b_preview
    AUTO_UPDATE_MODE = settings.auto_update_mode
    AUTO_UPDATE_REPO = settings.auto_update_repo
    AUTO_UPDATE_BRANCH = settings.auto_update_branch
    AUTO_UPDATE_INTERVAL = settings.auto_update_interval
    UPDATE_SHA_PATH = settings.update_sha_path
    PID_FILE_PATH = settings.pid_file_path
    SESSION_COOKIE = settings.session_cookie
    SPOTIFY_STATE_COOKIE = settings.spotify_state_cookie
    SESSION_TTL_SECONDS = settings.session_ttl_seconds
    SESSION_RENEW_AFTER_SECONDS = settings.session_renew_after_seconds
    PROFILE_PASSWORDS = dict(settings.profile_passwords)
    IPINFO_TOKEN = settings.ipinfo_token
    IPINFO_DB_PATH = settings.ipinfo_db_path


_apply_settings(_SETTINGS)


def reload_runtime_settings() -> config.Settings:
    """Перечитывает конфигурацию из `.env` и `os.environ` без инициализации БД."""
    global SECRET_KEY, _storage_initialized
    prev_data_dir = DATA_DIR
    new_settings = config.load_settings(ROOT, ENV_FILE_PATH)
    _apply_settings(new_settings)
    if new_settings.data_dir != prev_data_dir:
        SECRET_KEY = ""
        _storage_initialized = False
        _session_mgr.reset_revoked_cache()
        _geoip_service.clear_cache()
    return new_settings


def sync_env_file() -> bool:
    """Дописывает в .env параметры, появившиеся в .env.example после обновления.

    Существующие строки не меняются, поэтому правки пользователя в безопасности.
    Отключается переменной ENV_SYNC=0. Возвращает True, если файл был изменён.
    """
    try:
        import env_sync
    except Exception:
        return False
    if not env_sync.sync_enabled():
        return False
    try:
        result = env_sync.sync_env(ROOT)
    except Exception as exc:  # синхронизация не должна ронять сервер
        print(f"[env] синхронизация .env не удалась: {exc}", flush=True)
        return False
    if not result.ok:
        print(f"[env] не удалось обновить .env: {result.skipped_reason}", flush=True)
    elif result.changed:
        keys = ", ".join(result.added)
        print(f"[env] добавлено новых параметров: {len(result.added)} ({keys})", flush=True)
    return result.changed


# ----------------------------- профили -----------------------------
# Профиль = владелец набора коллекций (watchlist/gamelist/setup/wishlist).
# "krafen" — основной, существующие данные принадлежат ему; "danonsha" — личный
# профиль в /danonsha/ со своим входом и своим оформлением.


def profile_spec(profile: str | None) -> dict[str, Any]:
    return config.profile_spec(profile)


def profile_enabled(profile: str) -> bool:
    return bool(PROFILE_PASSWORDS.get(profile))


def profile_scope(profile: str) -> str:
    """Пространство имён для кэша; основной профиль сохраняет прежние ключи."""
    return config.profile_scope(profile)


def collection_key(profile: str, name: str) -> str:
    return config.collection_key(profile, name)


TMDB_BASE = config.TMDB_BASE
TMDB_IMAGE_BASE = config.TMDB_IMAGE_BASE
SHIKIMORI_BASE = config.SHIKIMORI_BASE
IGDB_BASE = config.IGDB_BASE
TWITCH_TOKEN_URL = config.TWITCH_TOKEN_URL
LASTFM_API_BASE = config.LASTFM_API_BASE
SPOTIFY_API_BASE = config.SPOTIFY_API_BASE
SPOTIFY_AUTH_URL = config.SPOTIFY_AUTH_URL
SPOTIFY_TOKEN_URL = config.SPOTIFY_TOKEN_URL
DISCORD_INVITE_BASE = config.DISCORD_INVITE_BASE

_UPDATE_SKIP_TOP_DIRS = {".git", ".github", ".venv", "venv", "__pycache__", "vods"}
_MAX_UPDATE_ZIP_BYTES = 64 * 1024 * 1024


def _is_pterodactyl_env() -> bool:
    return config.is_pterodactyl_env(ROOT)


def is_auto_update_enabled() -> bool:
    return config.is_auto_update_enabled(
        dotenv_values=_DOTENV_VALUES,
        auto_update_mode=AUTO_UPDATE_MODE,
        root=ROOT,
    )


def _is_protected_update_path(rel_posix: str, target: Path) -> bool:
    parts = [p for p in rel_posix.split("/") if p]
    if not parts or ".." in parts:
        return True
    top = parts[0]
    if top in _UPDATE_SKIP_TOP_DIRS:
        return True
    if len(parts) == 1 and (top == ".env" or (top.startswith(".env.") and top != ".env.example")):
        return True
    if top == "data":
        if len(parts) >= 2 and parts[1] in {".update_sha", "vod_thumbs", "vod_chats", "img_cache"}:
            return True
        name_lower = parts[-1].lower()
        is_user_db_or_json = (
            name_lower.endswith(".json")
            or name_lower.endswith(".db")
            or ".db-" in name_lower
            or ".sqlite" in name_lower
        )
        # Сохраняем живую БД и пользовательские JSON, если они уже созданы на диске
        if is_user_db_or_json and target.exists():
            return True
    return False


def _resolve_github_token() -> str:
    return config.resolve_github_token(_DOTENV_VALUES)


def _fetch_remote_branch_sha() -> tuple[str, str]:
    """Возвращает (sha, error_code). При успехе error_code == ''."""
    if not AUTO_UPDATE_REPO or "/" not in AUTO_UPDATE_REPO:
        return "", "invalid_repo"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "krafen-auto-updater/1.0",
    }
    gh_token = _resolve_github_token()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    api_url = f"https://api.github.com/repos/{AUTO_UPDATE_REPO}/commits/{AUTO_UPDATE_BRANCH}"
    try:
        resp = requests.get(api_url, headers=headers, timeout=8)
        if resp.status_code == 200:
            data = resp.json()
            sha = str(data.get("sha") or "").strip()
            if sha:
                return sha, ""
        return "", f"http_{resp.status_code}"
    except Exception as exc:
        return "", type(exc).__name__


_SAFE_GH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_GH_REF_RE = re.compile(r"^[A-Za-z0-9_./-]{1,120}$")
_ALLOWED_GH_ZIP_HOSTS = {"api.github.com", "github.com", "codeload.github.com"}


def _is_allowed_github_download_host(hostname: str) -> bool:
    h = (hostname or "").lower().rstrip(".")
    return h in _ALLOWED_GH_ZIP_HOSTS or h.endswith(".githubusercontent.com")


def _download_github_zip() -> bytes:
    if not _SAFE_GH_REPO_RE.fullmatch(AUTO_UPDATE_REPO) or not _SAFE_GH_REF_RE.fullmatch(AUTO_UPDATE_BRANCH):
        raise ValueError("invalid_auto_update_config")
    gh_token = _resolve_github_token()
    candidates: list[tuple[str, dict[str, str]]] = []
    api_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "krafen-auto-updater/1.0",
    }
    if gh_token:
        api_headers["Authorization"] = f"Bearer {gh_token}"
    # Для приватных репозиториев GitHub отдаёт архив именно через REST API /zipball/{ref}
    candidates.append(
        (f"https://api.github.com/repos/{AUTO_UPDATE_REPO}/zipball/{AUTO_UPDATE_BRANCH}", api_headers)
    )

    pub_headers = {"User-Agent": "krafen-auto-updater/1.0"}
    if gh_token:
        pub_headers["Authorization"] = f"Bearer {gh_token}"
    candidates.append(
        (f"https://codeload.github.com/{AUTO_UPDATE_REPO}/zip/refs/heads/{AUTO_UPDATE_BRANCH}", pub_headers)
    )
    candidates.append(
        (f"https://github.com/{AUTO_UPDATE_REPO}/archive/refs/heads/{AUTO_UPDATE_BRANCH}.zip", pub_headers)
    )

    last_err: Exception | None = None
    saw_404 = False
    for start_url, base_headers in candidates:
        try:
            cur_url = start_url
            cur_headers = dict(base_headers)
            for _hop in range(5):
                parsed = urlsplit(cur_url)
                if parsed.scheme != "https" or not _is_allowed_github_download_host(parsed.hostname or ""):
                    raise ValueError("disallowed_redirect_host")
                # Не пересылаем токен на CDN/S3 presigned URLs (*.githubusercontent.com)
                if (parsed.hostname or "").lower().endswith(".githubusercontent.com"):
                    cur_headers.pop("Authorization", None)
                with requests.get(cur_url, headers=cur_headers, stream=True, timeout=25, allow_redirects=False) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc:
                            raise RuntimeError("empty_redirect_location")
                        cur_url = loc
                        continue
                    if resp.status_code == 404:
                        saw_404 = True
                    resp.raise_for_status()
                    buf = io.BytesIO()
                    total = 0
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > _MAX_UPDATE_ZIP_BYTES:
                            raise ValueError("update_archive_too_large")
                        buf.write(chunk)
                    return buf.getvalue()
            raise RuntimeError("too_many_redirects")
        except Exception as exc:
            last_err = exc
    if saw_404 and not gh_token:
        raise RuntimeError(
            f"репозиторий {AUTO_UPDATE_REPO} приватный (404) — задайте GITHUB_TOKEN в .env (Contents: Read-only) или сделайте репозиторий публичным"
        )
    raise RuntimeError(f"не удалось скачать архив с GitHub ({last_err})")


def perform_github_update(*, force: bool = False, allow_zip_fallback_on_api_error: bool = True) -> dict[str, Any]:
    with _UPDATE_LOCK:
        saved_sha = ""
        try:
            if UPDATE_SHA_PATH.is_file():
                saved_sha = UPDATE_SHA_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            saved_sha = ""

        remote_sha, api_err = _fetch_remote_branch_sha()
        if not force and remote_sha and saved_sha and remote_sha == saved_sha:
            print(f"автообновление: актуальная версия ({remote_sha[:7]})", flush=True)
            return {
                "ok": True,
                "up_to_date": True,
                "sha": remote_sha,
                "updated": [],
                "server_changed": False,
            }
        if not remote_sha and not allow_zip_fallback_on_api_error:
            return {"ok": False, "error": f"github_api_{api_err}", "updated": [], "server_changed": False}

        try:
            raw_zip = _download_github_zip()
            updated_files: list[str] = []
            server_changed = False
            total_unpacked = 0

            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        continue
                    if info.file_size > _MAX_UPDATE_ZIP_BYTES:
                        raise ValueError("zip_entry_too_large")
                    total_unpacked += max(0, int(info.file_size))
                    if total_unpacked > _MAX_UPDATE_ZIP_BYTES * 4:
                        raise ValueError("zip_unpacked_too_large")
                    raw_name = info.filename.replace("\\", "/").lstrip("/")
                    if "/" not in raw_name:
                        continue
                    _, _, rel_posix = raw_name.partition("/")
                    rel_posix = rel_posix.strip("/")
                    if not rel_posix:
                        continue

                    target = (ROOT / rel_posix).resolve()
                    try:
                        target.relative_to(ROOT)
                    except ValueError:
                        continue

                    if _is_protected_update_path(rel_posix, target):
                        continue

                    new_bytes = zf.read(info)
                    if target.is_file():
                        try:
                            old_hash = hashlib.sha256(target.read_bytes()).hexdigest()
                            new_hash = hashlib.sha256(new_bytes).hexdigest()
                            if old_hash == new_hash:
                                continue
                        except OSError:
                            pass

                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = target.with_name(f".{target.name}.upd.{os.getpid()}")
                    try:
                        tmp_path.write_bytes(new_bytes)
                        os.replace(tmp_path, target)
                    finally:
                        if tmp_path.exists():
                            with contextlib.suppress(OSError):
                                tmp_path.unlink()

                    updated_files.append(rel_posix)
                    if rel_posix == "server.py":
                        server_changed = True

            if remote_sha:
                with contextlib.suppress(OSError):
                    DATA_DIR.mkdir(parents=True, exist_ok=True)
                    UPDATE_SHA_PATH.write_text(remote_sha + "\n", encoding="utf-8")

            sha_label = f" [{AUTO_UPDATE_BRANCH} @ {remote_sha[:7]}]" if remote_sha else f" [{AUTO_UPDATE_BRANCH}]"
            if updated_files:
                preview = ", ".join(updated_files[:8])
                more = f" и ещё {len(updated_files) - 8}" if len(updated_files) > 8 else ""
                print(
                    f"автообновление: обновлено файлов: {len(updated_files)} ({preview}{more}){sha_label}",
                    flush=True,
                )
            else:
                print(f"автообновление: все файлы актуальны{sha_label}", flush=True)

            return {
                "ok": True,
                "up_to_date": len(updated_files) == 0,
                "sha": remote_sha or saved_sha,
                "updated": updated_files,
                "server_changed": server_changed,
            }
        except Exception as exc:
            print(f"автообновление: ошибка обновления ({exc}) — продолжаю с локальными файлами", flush=True)
            return {"ok": False, "error": "update_failed", "updated": [], "server_changed": False}


_HEADLESS_LOG_FH: Any = None
_CONSOLE_TEE_LOG_FH: Any = None
_ACTIVE_REC_PROC: subprocess.Popen | None = None
_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_AUTOSTART_REG_NAME = "KrafenServer"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_CLI_MGMT_FLAGS = {
    "--install-autostart": "install",
    "--uninstall-autostart": "uninstall",
    "--restart": "restart",
    "--stop": "stop",
    "--status": "status",
}


class _TeeLogStream:
    """Дублирует вывод обычной консоли в data/server.log без ANSI-кодов."""

    def __init__(self, primary: Any, log_fh: Any) -> None:
        self._primary = primary
        self._log_fh = log_fh
        self.encoding = getattr(primary, "encoding", "utf-8") or "utf-8"

    def write(self, s: str) -> int:
        n = self._primary.write(s)
        if s:
            with contextlib.suppress(Exception):
                self._log_fh.write(_ANSI_ESCAPE_RE.sub("", s))
                self._log_fh.flush()
        return n

    def flush(self) -> None:
        with contextlib.suppress(Exception):
            self._primary.flush()
        with contextlib.suppress(Exception):
            self._log_fh.flush()

    def isatty(self) -> bool:
        try:
            return bool(self._primary.isatty())
        except Exception:
            return False

    def fileno(self) -> int:
        return self._primary.fileno()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._primary, name)


def _has_cli_mgmt_flag() -> bool:
    return any(flag in sys.argv[1:] for flag in _CLI_MGMT_FLAGS)


def _is_headless_process() -> bool:
    if _has_cli_mgmt_flag():
        return False
    if "--background" in sys.argv[1:] or os.environ.get("KRAFEN_HEADLESS") == "1":
        return True
    if sys.stdout is None or sys.stderr is None:
        return True
    exe_stem = Path(sys.executable).stem.lower()
    if exe_stem.startswith(("pythonw", "pyw")):
        return True
    for stream in (sys.stdout, sys.stderr):
        name = str(getattr(stream, "name", "") or "").lower()
        if name in {"nul", "/dev/null"} or name.endswith(("\\nul", "/nul")):
            return True
    return False


def _open_rotating_server_log() -> Any:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DATA_DIR / "server.log"
    if log_path.is_file() and log_path.stat().st_size > 10 * 1024 * 1024:
        bak = DATA_DIR / "server.log.old"
        with contextlib.suppress(OSError):
            bak.unlink(missing_ok=True)
            log_path.replace(bak)
    return open(log_path, "a", encoding="utf-8", buffering=1, errors="replace")


def _reexec_current_process() -> None:
    os.environ["_KRAFEN_REEXEC"] = "1"
    script_path = str((ROOT / "server.py").resolve())
    print("автообновление: server.py изменился — перезапускаю процесс...", flush=True)
    if _ACTIVE_REC_PROC is not None and _ACTIVE_REC_PROC.poll() is None:
        with contextlib.suppress(Exception):
            _ACTIVE_REC_PROC.terminate()
            _ACTIVE_REC_PROC.wait(timeout=3)
    if _read_pid_file() == os.getpid():
        with contextlib.suppress(OSError):
            PID_FILE_PATH.unlink(missing_ok=True)
    if os.name != "nt":
        os.execv(sys.executable, [sys.executable, script_path, *sys.argv[1:]])
    elif _HEADLESS_LOG_FH is not None or threading.current_thread() is not threading.main_thread():
        was_headless = _HEADLESS_LOG_FH is not None
        for fh in (_HEADLESS_LOG_FH, _CONSOLE_TEE_LOG_FH):
            if fh is not None:
                with contextlib.suppress(Exception):
                    fh.flush()
                    fh.close()
        exe_dir = Path(sys.executable).resolve().parent
        py_console = exe_dir / "python.exe"
        helper_py = str(py_console if py_console.is_file() else Path(sys.executable).resolve())
        target_args = [sys.executable, script_path, *sys.argv[1:]]
        if was_headless and "--background" not in target_args:
            target_args.append("--background")
        flags = _WIN_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0)
        helper_code = (
            "import subprocess, time; "
            "time.sleep(1.2); "
            f"subprocess.Popen({target_args!r}, cwd={str(ROOT)!r}, "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
            f"creationflags={flags})"
        )
        env = os.environ.copy()
        if was_headless:
            env["KRAFEN_HEADLESS"] = "1"
        subprocess.Popen(
            [helper_py, "-c", helper_code],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        os._exit(0)
    else:
        code = subprocess.call([sys.executable, script_path, *sys.argv[1:]])
        raise SystemExit(code)


def _configure_stdio_utf8(*, mirror_console_to_log: bool = False) -> None:
    global _HEADLESS_LOG_FH, _CONSOLE_TEE_LOG_FH
    if _is_headless_process():
        if _HEADLESS_LOG_FH is None:
            try:
                _HEADLESS_LOG_FH = _open_rotating_server_log()
                sys.stdout = _HEADLESS_LOG_FH
                sys.stderr = _HEADLESS_LOG_FH
            except OSError:
                pass
        return

    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            with contextlib.suppress(Exception):
                _stream.reconfigure(encoding="utf-8", errors="replace")

    if mirror_console_to_log and _CONSOLE_TEE_LOG_FH is None and not _has_cli_mgmt_flag():
        try:
            _CONSOLE_TEE_LOG_FH = _open_rotating_server_log()
            if sys.stdout is not None and not isinstance(sys.stdout, _TeeLogStream):
                sys.stdout = _TeeLogStream(sys.stdout, _CONSOLE_TEE_LOG_FH)
            if sys.stderr is not None and not isinstance(sys.stderr, _TeeLogStream):
                sys.stderr = _TeeLogStream(sys.stderr, _CONSOLE_TEE_LOG_FH)
        except OSError:
            pass


def _is_local_port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return True
    except OSError:
        return False


def _read_pid_file() -> int | None:
    try:
        if PID_FILE_PATH.is_file():
            val = int(PID_FILE_PATH.read_text(encoding="utf-8").strip())
            return val if val > 0 else None
    except Exception:
        pass
    return None


def _stop_running_server() -> bool:
    pid = _read_pid_file()
    if not pid or pid == os.getpid():
        return False
    stopped = False
    if os.name == "nt":
        # Безопасно проверяем, что этот PID действительно python/pythonw
        chk = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_WIN_NO_WINDOW,
            check=False,
        )
        out_lower = (chk.stdout or "").lower()
        if "python" in out_lower or "py.exe" in out_lower or "pyw.exe" in out_lower:
            res = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_WIN_NO_WINDOW,
                check=False,
            )
            stopped = res.returncode == 0
    else:
        try:
            os.kill(pid, 15)
            stopped = True
        except OSError:
            pass
    if stopped:
        with contextlib.suppress(OSError):
            PID_FILE_PATH.unlink(missing_ok=True)
        for _ in range(20):
            if not _is_local_port_open(PORT):
                break
            time.sleep(0.15)
    return stopped


def _spawn_background_server() -> Path:
    exe_dir = Path(sys.executable).resolve().parent
    pythonw = exe_dir / "pythonw.exe"
    launcher_exe = pythonw if pythonw.is_file() else Path(sys.executable).resolve()
    script_path = (ROOT / "server.py").resolve()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DATA_DIR / "server.log"
    if not log_path.exists():
        with contextlib.suppress(OSError):
            log_path.touch()
    env = os.environ.copy()
    env["KRAFEN_HEADLESS"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    flags = _WIN_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [str(launcher_exe), str(script_path), "--background"],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    for _ in range(30):
        if _is_local_port_open(PORT):
            break
        time.sleep(0.1)
    return launcher_exe


def _manage_autostart_cli(action: str) -> int:
    if action == "stop":
        if _stop_running_server():
            print("Фоновый сервер (и автозапись) остановлены.")
        elif _is_local_port_open(PORT):
            print(f"Порт {PORT} занят другим окном/процессом (PID-файл не найден) — закройте открытое окно терминала.")
        else:
            print("Сервер сейчас не запущен.")
        return 0

    if action == "status":
        running = _is_local_port_open(PORT)
        pid = _read_pid_file()
        reg_val = None
        if os.name == "nt":
            import winreg

            with contextlib.suppress(FileNotFoundError, OSError):
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
                    reg_val, _ = winreg.QueryValueEx(key, _AUTOSTART_REG_NAME)
        print(f"Автозапуск Windows: {'ВКЛЮЧЁН (' + str(reg_val) + ')' if reg_val else 'выключен'}")
        print(f"Статус сервера (порт {PORT}): {'РАБОТАЕТ' + (f' (PID {pid})' if pid else '') if running else 'не запущен'}")
        log_path = DATA_DIR / "server.log"
        if log_path.is_file():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
            if lines:
                print(f"\nПоследние строки {log_path}:")
                for ln in lines:
                    print(f"  {ln}")
        return 0

    if os.name != "nt":
        print("На Linux используйте systemd-юнит krafen.service: sudo systemctl enable --now krafen")
        return 0

    import winreg  # стандартная библиотека Windows Python

    exe_dir = Path(sys.executable).resolve().parent
    pythonw = exe_dir / "pythonw.exe"
    launcher_exe = pythonw if pythonw.is_file() else Path(sys.executable).resolve()
    script_path = (ROOT / "server.py").resolve()
    cmd_str = f'"{launcher_exe}" "{script_path}" --background'

    if action == "restart":
        # Если запись в автозагрузке уже есть — обновим команду до актуальной (--background)
        with contextlib.suppress(FileNotFoundError, OSError):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as rkey:
                winreg.QueryValueEx(rkey, _AUTOSTART_REG_NAME)
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as wkey:
                winreg.SetValueEx(wkey, _AUTOSTART_REG_NAME, 0, winreg.REG_SZ, cmd_str)
        was_stopped = _stop_running_server()
        if not _is_local_port_open(PORT):
            _spawn_background_server()
            state_word = "перезапущен" if was_stopped else "запущен"
            print(f"Фоновый сервер {state_word} на порту {PORT}.")
            print(f"Логи пишутся в: {DATA_DIR / 'server.log'}")
        else:
            print(f"Порт {PORT} занят открытым окном терминала — закройте его и повторите команду.")
        return 0

    if action == "install":
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, _AUTOSTART_REG_NAME, 0, winreg.REG_SZ, cmd_str)
        print(f"Автозапуск включён в Windows (HKCU\\...\\Run -> {_AUTOSTART_REG_NAME}):")
        print(f"  {cmd_str}")
        print(f"Логи фонового режима пишутся в: {DATA_DIR / 'server.log'}")
        was_stopped = _stop_running_server()
        if not _is_local_port_open(PORT):
            _spawn_background_server()
            if was_stopped:
                print(f"Фоновый сервер перезапущен на порту {PORT}.")
            else:
                print(f"Сервер сразу запущен в фоне (без окна) на порту {PORT}.")
        else:
            print(
                f"Сервер сейчас уже запущен на порту {PORT} в открытом окне консоли. "
                "Закройте то окно и выполните py server.py --restart, чтобы перевести работу в тихий фоновый режим."
            )
        print("Управление: py server.py --status | py server.py --restart | py server.py --stop | py server.py --uninstall-autostart")
        return 0

    if action == "uninstall":
        removed = False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _AUTOSTART_REG_NAME)
                removed = True
        except FileNotFoundError:
            pass
        stopped = _stop_running_server()
        print("Автозапуск отключён." if removed else "Запись автозапуска не найдена (уже отключена).")
        if stopped:
            print("Фоновый сервер остановлен.")
        return 0

    return 1


_startup_auto_update_done = False


def _maybe_run_startup_auto_update() -> None:
    global _startup_auto_update_done
    if _startup_auto_update_done:
        return
    _startup_auto_update_done = True
    if not is_auto_update_enabled():
        return
    if os.environ.get("_KRAFEN_REEXEC") == "1":
        os.environ.pop("_KRAFEN_REEXEC", None)
        return
    upd = perform_github_update(force=False, allow_zip_fallback_on_api_error=True)
    if upd.get("ok") and upd.get("server_changed"):
        _reexec_current_process()


def _cf_api_call(method: str, url: str, auth_headers: dict[str, str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "krafen-cf-helper/1.0",
        **auth_headers,
    }
    raw_body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return {"success": False, "errors": [{"code": exc.code, "message": body[:200]}]}
    except Exception as exc:
        return {"success": False, "errors": [{"message": str(exc)}]}


def _disable_cloudflare_ech_cli(extra_args: list[str]) -> int:
    """
    Отключает TLS ECH (Encrypted Client Hello) и включает HTTP/3 (QUIC) + 0-RTT
    в бесплатной зоне Cloudflare через официальный API v4 (для обхода блокировки ECH на ТСПУ в РФ).
    """
    print("=== Настройка зоны Cloudflare для работы из РФ (отключение TLS ECH + включение HTTP/3) ===")
    domain = (
        os.environ.get("CF_DOMAIN")
        or (urlsplit(PUBLIC_ORIGIN).hostname if PUBLIC_ORIGIN else "")
        or "krafen.me"
    ).strip().lower()
    zone_id = (os.environ.get("CF_ZONE_ID") or "").strip()
    api_token = (os.environ.get("CF_API_TOKEN") or "").strip()
    cf_email = (os.environ.get("CF_EMAIL") or "").strip()
    cf_global_key = (os.environ.get("CF_GLOBAL_KEY") or "").strip()

    pos = [a.strip() for a in extra_args if a.strip() and not a.startswith("-")]
    if len(pos) == 1:
        api_token = pos[0]
    elif len(pos) >= 2:
        if "@" in pos[0]:
            cf_email, cf_global_key = pos[0], pos[1]
            if len(pos) >= 3:
                domain = pos[2].lower()
        else:
            zone_id, api_token = pos[0], pos[1]

    if not api_token and not (cf_email and cf_global_key):
        print(f"Домен: {domain}")
        print("В бесплатном тарифе Cloudflare переключатель ECH в браузере закрыт, но через API он отключается бесплатно.")
        print("Где взять ключ (любой из двух вариантов за 15 секунд):")
        print("  Вариант А (проще всего): Cloudflare → My Profile → API Tokens → Global API Key → View")
        print("  Вариант Б: API Token с правами Zone → Zone Settings → Edit и Zone → SSL and Certificates → Edit\n")
        try:
            entered = input("Введите API Token ИЛИ ваш Email от Cloudflare: ").strip()
        except EOFError:
            entered = ""
        if not entered:
            print("Отменено: ключ не указан.")
            return 1
        if "@" in entered:
            cf_email = entered
            try:
                cf_global_key = input("Введите Global API Key: ").strip()
            except EOFError:
                cf_global_key = ""
        else:
            api_token = entered

    if cf_email and cf_global_key:
        auth_headers = {"X-Auth-Email": cf_email, "X-Auth-Key": cf_global_key}
    elif api_token:
        auth_headers = {"Authorization": f"Bearer {api_token}"}
    else:
        print("Ошибка: не указан API Token или пара Email + Global API Key.")
        return 1

    if not zone_id:
        z_resp = _cf_api_call("GET", f"https://api.cloudflare.com/client/v4/zones?name={quote(domain)}", auth_headers)
        zones = z_resp.get("result") if isinstance(z_resp.get("result"), list) else []
        if not zones:
            z_all = _cf_api_call("GET", "https://api.cloudflare.com/client/v4/zones?per_page=50", auth_headers)
            all_list = z_all.get("result") if isinstance(z_all.get("result"), list) else []
            for z in all_list:
                if isinstance(z, dict) and str(z.get("name") or "").lower() == domain:
                    zones = [z]
                    break
            if not zones and len(all_list) == 1:
                zones = all_list
        if not zones:
            errs = z_resp.get("errors") or []
            print(f"Не удалось найти зону {domain} в Cloudflare: {errs or 'проверьте права ключа'}")
            return 1
        zone_id = str(zones[0].get("id") or "").strip()
        domain = str(zones[0].get("name") or domain)

    print(f"Зона найдена: {domain} ({zone_id})")
    settings_to_apply = [
        ("ech", "off", "TLS ECH (Encrypted Client Hello)"),
        ("rocket_loader", "off", "Rocket Loader (совместимость со строгим CSP nonce)"),
        ("email_obfuscation", "off", "Email Obfuscation (защита целостности скриптов)"),
        ("http3", "on", "HTTP/3 (QUIC поверх UDP)"),
        ("0rtt", "on", "0-RTT Connection Resumption"),
    ]
    ech_ok = False
    for setting_id, target_val, label in settings_to_apply:
        res = _cf_api_call(
            "PATCH",
            f"https://api.cloudflare.com/client/v4/zones/{zone_id}/settings/{setting_id}",
            auth_headers,
            {"id": setting_id, "value": target_val},
        )
        if res.get("success"):
            actual = (res.get("result") or {}).get("value", target_val)
            print(f"  [OK] {label}: {actual}")
            if setting_id == "ech" and actual == "off":
                ech_ok = True
        else:
            errs = res.get("errors") or []
            print(f"  [!] {label}: не удалось изменить ({errs})")

    if ech_ok:
        print("\nГотово! ECH отключён. Запись HTTPS в DNS обновится за 1–3 минуты.")
        print("Чтобы проверить сразу без ожидания кэша браузера — откройте сайт в режиме Инкогнито")
        print("или очистите DNS-кэш браузера (chrome://net-internals/#dns → Clear host cache).")
        return 0
    print("\nВнимание: параметр ECH не изменился. Попробуйте использовать Global API Key (Email + Global API Key).")
    return 1


_storage_init_lock = threading.RLock()
_storage_initialized = False
_env_sync_done = False


def ensure_directories() -> None:
    """Создаёт рабочие каталоги хранения и записей."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RECORD_DIR.mkdir(parents=True, exist_ok=True)


def init_storage(*, force: bool = False) -> None:
    """Явно создаёт каталоги, инициализирует SQLite-базы и ключ сессий."""
    global _storage_initialized
    with _storage_init_lock:
        if _storage_initialized and not force:
            return
        ensure_directories()
        init_auth_db()
        ensure_secret_key()
        init_db()
        init_analytics_db()
        _storage_initialized = True


def ensure_storage_initialized() -> None:
    """Потокобезопасный идемпотентный барьер готовности хранилища."""
    if _storage_initialized:
        return
    init_storage(force=False)


def init_infrastructure(*, sync_env: bool = True) -> None:
    """Явная инициализация инфраструктуры перед стартом приложения."""
    global _env_sync_done
    with _storage_init_lock:
        if sync_env and not _env_sync_done:
            _env_sync_done = True
            if sync_env_file():
                reload_runtime_settings()
    init_storage(force=False)


@contextlib.asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    await asyncio.to_thread(_maybe_run_startup_auto_update)
    await asyncio.to_thread(init_infrastructure)
    await asyncio.to_thread(_ipinfo_get_reader)
    if sys.platform == "win32":
        loop = asyncio.get_running_loop()
        prev_handler = loop.get_exception_handler()

        def _win32_loop_exception_handler(lp: asyncio.AbstractEventLoop, ctx: dict[str, Any]) -> None:
            exc = ctx.get("exception")
            if isinstance(exc, ConnectionResetError) or (
                isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054)
            ):
                return
            if prev_handler is not None:
                prev_handler(lp, ctx)
            else:
                lp.default_exception_handler(ctx)

        loop.set_exception_handler(_win32_loop_exception_handler)
    _start_analytics_flusher()
    _geo_startup_warnings()
    _start_ipinfo_updater()
    _start_drive_vods_poller()
    _start_twitch_push_poller()
    _start_health_alert_poller()
    _start_daily_tg_backup_scheduler()
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            flush_analytics_buffer()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_app_lifespan)


def init_app(*, sync_env: bool = True) -> FastAPI:
    """Явно инициализирует инфраструктуру и возвращает экземпляр FastAPI."""
    init_infrastructure(sync_env=sync_env)
    return app


VALID_TYPES = config.VALID_TYPES
VALID_STATUSES = config.VALID_STATUSES
VALID_GAME_STATUSES = config.VALID_GAME_STATUSES
VALID_SETUP_SECTIONS = config.VALID_SETUP_SECTIONS
VALID_SETUP_ICONS = config.VALID_SETUP_ICONS
VALID_WISH_CATEGORIES = config.VALID_WISH_CATEGORIES
VALID_WISH_STATUSES = config.VALID_WISH_STATUSES
VALID_CURRENCIES = config.VALID_CURRENCIES
VALID_WISH_PRIORITIES = config.VALID_WISH_PRIORITIES
ITEM_ID_PATTERN = config.ITEM_ID_PATTERN

# Расширения коллекций: теги, избранное, оценки и рецензии watchlist
MAX_TAGS = config.MAX_TAGS
MAX_TAG_LEN = config.MAX_TAG_LEN
MAX_WATCHLIST_RATING = config.MAX_WATCHLIST_RATING

MIME = config.MIME
LIST_SPECS = config.LIST_SPECS

_api_cache = ApiCache()
_twitch_token: dict[str, Any] = {}
_igdb_token: dict[str, Any] = {}

_auth_repo = AuthRepository(lambda: AUTH_DB_PATH, lock=_db_lock)
_kv_repo = KVRepository(lambda: AUTH_DB_PATH, lock=_db_lock)
_collections_repo = CollectionsRepository(lambda: DB_PATH, lock=_db_lock)
_collections_service = CollectionsService(
    _collections_repo,
    list_specs=LIST_SPECS,
)
_list_cache = _collections_service._cache
_list_cache_lock = _collections_service._cache_lock
_suggestions_repo = SuggestionsRepository(lambda: DB_PATH, lock=_db_lock)
_session_mgr = SessionManager(
    _auth_repo,
    secret_key_provider=lambda: get_secret_key(),
    profile_passwords_provider=lambda: PROFILE_PASSWORDS,
    admin_password_provider=lambda: ADMIN_PASSWORD,
    session_ttl_seconds=lambda: SESSION_TTL_SECONDS,
    session_renew_after_seconds=lambda: SESSION_RENEW_AFTER_SECONDS,
)
_security_ctx = SecurityContext(lambda: _SETTINGS)
_rate_limiter = RateLimiter()
_rate_lock = _rate_limiter.lock
_rate_buckets = _rate_limiter.buckets
_notifications = NotificationService(
    token_provider=lambda: TELEGRAM_BOT_TOKEN,
    chat_id_provider=lambda: TELEGRAM_ADMIN_CHAT_ID,
)
_alert_lock = _notifications.lock
_alert_cooldowns = _notifications.cooldowns
_http_5xx_timestamps = _notifications.http_5xx_timestamps
_analytics_repo = AnalyticsRepository(lambda: ANALYTICS_DB_PATH, lock=_analytics_db_lock)
_geoip_service = GeoIPService(
    ipinfo_db_path_provider=lambda: IPINFO_DB_PATH,
    ipinfo_token_provider=lambda: IPINFO_TOKEN,
)
_analytics_service = AnalyticsService(
    _analytics_repo,
    geoip=_geoip_service,
    secret_key_provider=lambda: get_secret_key(),
    client_ip_fn=lambda req: client_ip(req),
    is_trusted_proxy_fn=lambda req: _is_trusted_proxy_peer(req),
    effective_host_fn=lambda req: _effective_request_host(req),
    public_origin_provider=lambda: PUBLIC_ORIGIN,
    safe_name_fn=lambda v: safe_name(v),
    on_5xx_fn=lambda code, path: _notifications.record_5xx(code, path),
    country_labels=_COUNTRY_LABELS,
)
_vod_traffic_recorder: VodTrafficRecorder = _analytics_service.record_vod_stream_bytes
_analytics_buf_lock = _analytics_service.buf_lock
_buf_daily = _analytics_service.buf_daily
_buf_hourly = _analytics_service.buf_hourly
_buf_visitors = _analytics_service.buf_visitors
_buf_hourly_visitors = _analytics_service.buf_hourly_visitors
_buf_pages = _analytics_service.buf_pages
_buf_referrers = _analytics_service.buf_referrers
_buf_devices = _analytics_service.buf_devices
_buf_vods = _analytics_service.buf_vods
_active_visitors = _analytics_service.active_visitors
_recent_vod_events = _analytics_service.recent_vod_events


def _set_drive_sync_ts(ts: float) -> None:
    global _drive_sync_ts
    with _drive_sync_lock:
        _drive_sync_ts = ts


class _ServerMediaSearchAdapter:
    """Адаптер поиска медиаконтента для ListImportService до выделения интеграций в Срезе 5."""

    def find_first(self, *, target: str, media_type: str, query: str) -> dict[str, Any] | None:
        if target == "gamelist":
            resp = search_igdb(query)
        elif media_type == "anime":
            resp = search_shikimori(query)
        else:
            tp = media_type if media_type in {"movie", "series"} else "movie"
            resp = search_tmdb(query, tp)
        if getattr(resp, "status_code", 500) != 200:
            return None
        data = json.loads(resp.body.decode("utf-8"))
        first = (data.get("results") or [None])[0]
        return first if isinstance(first, dict) else None


_suggestions_service = SuggestionsService(
    _suggestions_repo,
    collections_service=_collections_service,
    maybe_send_tg_alert_fn=lambda kind, msg, cooldown_s=3600.0: _notifications.maybe_send_alert(
        kind, msg, cooldown_s=cooldown_s
    ),
)
_list_import_service = ListImportService(
    collections_service=_collections_service,
    media_search=_ServerMediaSearchAdapter(),
    list_specs=LIST_SPECS,
)
_wrapped_service = WrappedService(
    _collections_repo,
    analytics_repository=_analytics_repo,
    analytics_service=_analytics_service,
)
_backup_service = BackupService(
    root_dir=lambda: ROOT,
    db_path_provider=lambda: DB_PATH,
    analytics_db_path_provider=lambda: ANALYTICS_DB_PATH,
    img_cache_dir_provider=lambda: IMG_CACHE_DIR,
    collections_service=_collections_service,
    kv_repo=_kv_repo,
    list_specs=LIST_SPECS,
    safe_name_fn=lambda v: safe_name(v),
    tg_bot_token_provider=lambda: TELEGRAM_BOT_TOKEN,
    tg_chat_id_provider=lambda: TELEGRAM_ADMIN_CHAT_ID,
    tg_backup_daily_provider=lambda: TG_BACKUP_DAILY,
    audit_log_fn=lambda req, action, status="ok", detail="": _analytics_service.log_admin_event(req, action, status, detail),
)
_admin_service = AdminService(
    settings_provider=lambda: _SETTINGS,
    analytics_service=_analytics_service,
    collections_service=_collections_service,
    suggestions_service=_suggestions_service,
    auth_repo=_kv_repo,
    kv_repo=_kv_repo,
    api_cache=_api_cache,
    rate_buckets_count_fn=lambda: len(_rate_buckets),
    list_vods_fn=lambda **kw: list_vods(**kw),
    vod_cache_stem_fn=lambda vid: _vod_cache_stem(vid),
    sync_drive_vods_fn=lambda fid, force: _sync_drive_vods_worker(fid, force=force),
    drive_sync_ts_provider=lambda: _drive_sync_ts,
    set_drive_sync_ts_fn=_set_drive_sync_ts,
    recorder_alive_fn=lambda: bool(_ACTIVE_REC_PROC is not None and _ACTIVE_REC_PROC.poll() is None),
    safe_name_fn=lambda v: safe_name(v),
    send_tg_message_fn=lambda msg: _notifications.send_message(msg),
)


# ----------------------------- SQLite хранилище (делегировано в krafen_app.repositories) -----------------------------

SCHEMA_SQL = _col_repo_mod.SCHEMA_SQL


@contextlib.contextmanager
def db_connect():
    with sqlite_connect(DB_PATH) as conn:
        yield conn


@contextlib.contextmanager
def auth_db_connect():
    with sqlite_connect(AUTH_DB_PATH, restrict_permissions=True) as conn:
        yield conn


_normalize_legacy_list = _col_repo_mod.normalize_legacy_list
_load_tags = _col_repo_mod.load_tags
_select_collection_items = _col_repo_mod.select_collection_items
_write_collection_items = _col_repo_mod.write_collection_items


def kv_get(key: str, default: Any = None) -> Any:
    return _kv_repo.get(key, default)


def kv_set(key: str, value: Any) -> None:
    _kv_repo.set(key, value)


def init_auth_db() -> None:
    _kv_repo.init_schema_and_migrate(DATA_DIR)
    _auth_repo.init_schema()


def resolve_secret_key() -> str:
    env_secret = os.environ.get("SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    return _kv_repo.get_or_create_session_secret()


def ensure_secret_key() -> str:
    global SECRET_KEY
    if SECRET_KEY:
        return SECRET_KEY
    SECRET_KEY = resolve_secret_key()
    return SECRET_KEY


def get_secret_key() -> str:
    if SECRET_KEY:
        return SECRET_KEY
    ensure_storage_initialized()
    return ensure_secret_key()


def read_list(name: str, use_cache: bool = True, owner: str = DEFAULT_PROFILE) -> dict[str, Any]:
    return _collections_service.read_list(name, use_cache=use_cache, owner=owner)


def update_list_atomic(
    name: str, expected_revision: int, items: list[dict[str, Any]], owner: str = DEFAULT_PROFILE
) -> tuple[bool, dict[str, Any]]:
    return _collections_service.update_list_atomic(name, expected_revision, items, owner=owner)


def read_tokens() -> dict[str, Any]:
    return _kv_repo.read_tokens()


def write_tokens(value: dict[str, Any]) -> None:
    _kv_repo.write_tokens(value)


# ----------------------------- утилиты и безопасность -----------------------------


def year_from(value: Any) -> str:
    match = re.search(r"\d{4}", str(value or ""))
    return match.group(0) if match else "-"


def year_from_unix(value: Any) -> str:
    try:
        ts = int(value)
        if ts <= 0:
            return "-"
        return str(time.gmtime(ts).tm_year)
    except Exception:
        return "-"


def _session_hmac_key(profile: str = DEFAULT_PROFILE) -> bytes:
    return _session_mgr.hmac_key(profile)


def sign(value: str, profile: str = DEFAULT_PROFILE) -> str:
    return _session_mgr.sign(value, profile)


_revoked_sessions_lock = _session_mgr._revoked_lock
_revoked_sessions = _session_mgr._revoked_sessions


def _ensure_revoked_sessions_loaded() -> None:
    _session_mgr.ensure_revoked_loaded()


def create_session(profile: str = DEFAULT_PROFILE) -> str:
    return _session_mgr.create_session(profile)


def verify_session(token: str | None, profile: str = DEFAULT_PROFILE) -> bool:
    return _session_mgr.verify_session(token, profile)


def session_needs_renewal(token: str | None, profile: str = DEFAULT_PROFILE) -> bool:
    return _session_mgr.session_needs_renewal(token, profile)


def revoke_session(token: str | None, profile: str = DEFAULT_PROFILE) -> None:
    _session_mgr.revoke_session(token, profile)


def request_profile(request: Request) -> str:
    return _session_mgr.request_profile(request)


def session_cookie_name(request: Request) -> str:
    return _session_mgr.session_cookie_name(request)


def require_admin(request: Request, profile: str | None = None) -> None:
    _session_mgr.require_admin(request, profile)


_CLOUDFLARE_NETS = _csrf_mod.CLOUDFLARE_NETS
_parse_extra_trusted_nets = _csrf_mod.parse_extra_trusted_nets
_EXTRA_TRUSTED_PROXY_NETS = _parse_extra_trusted_nets(TRUST_PROXY_MODE)
_SAFE_HOST_RE = _csrf_mod.SAFE_HOST_RE


def _is_trusted_proxy_peer(request: Request) -> bool:
    return _security_ctx.is_trusted_proxy_peer(request)


def _effective_request_host(request: Request) -> str:
    return _security_ctx.effective_request_host(request)


def _is_e2b_preview_request(request: Request) -> bool:
    return _security_ctx.is_e2b_preview_request(request)


def _is_cloudflare_peer(request: Request) -> bool:
    return _security_ctx.is_cloudflare_peer(request)


def is_https_request(request: Request) -> bool:
    return _security_ctx.is_https_request(request)


def require_same_origin(request: Request) -> None:
    _security_ctx.require_same_origin(request)


def cookie_header(request: Request, name: str, value: str, max_age: int, path: str = "/") -> str:
    return _security_ctx.cookie_header(request, name, value, max_age, path)


def client_ip(request: Request) -> str:
    return _security_ctx.client_ip(request)


_MAX_RATE_BUCKETS = 4096


def _prune_rate_buckets_locked(now: float, max_age: float = 300.0) -> None:
    _rate_limiter.prune_locked(now, max_age)


def rate_limit(request: Request, name: str, limit: int = 60, period: int = 60) -> None:
    _rate_limiter.check(client_ip(request), name, limit, period)


def _check_admin_failed_login_guard(request: Request, profile: str = DEFAULT_PROFILE) -> None:
    _rate_limiter.check_failed_login(client_ip(request), profile)


def _record_admin_failed_login(request: Request, profile: str = DEFAULT_PROFILE) -> None:
    _rate_limiter.record_failed_login(client_ip(request), profile)


def j(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    response = JSONResponse(body, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    if headers:
        for key, value in headers.items():
            response.headers[key] = value
    return response


def cached_api_get(key: str) -> tuple[int, dict[str, Any]] | None:
    return _api_cache.get(key)


def cached_api_set(key: str, ttl: float, status: int, payload: dict[str, Any]) -> None:
    _api_cache.set(key, ttl, status, payload)


# ----------------------------- нормализация списков (делегировано в krafen_app.services) -----------------------------

_safe_int = _col_svc_mod.safe_int
clean_string_array = _col_svc_mod.clean_string_array
clean_tags = _col_svc_mod.clean_tags
normalize_watchlist_item = _col_svc_mod.normalize_watchlist_item
normalize_gamelist_item = _col_svc_mod.normalize_gamelist_item
normalize_setup_item = _col_svc_mod.normalize_setup_item
normalize_wishlist_item = _col_svc_mod.normalize_wishlist_item
NORMALIZERS = _col_svc_mod.NORMALIZERS

DEFAULT_DRIVE_VODS = _col_repo_mod.DEFAULT_DRIVE_VODS
_ensure_columns = _col_repo_mod.ensure_columns
_COLLECTION_EXTRA_COLUMNS = _col_repo_mod.COLLECTION_EXTRA_COLUMNS
_COLLECTION_TABLES = _col_repo_mod.COLLECTION_TABLES
_migrate_collections_to_owners = _col_repo_mod.migrate_collections_to_owners


def _table_columns(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return conn.execute(f"PRAGMA table_info({table})").fetchall()


def init_db() -> None:
    _collections_repo.init_schema_and_seed(
        data_dir=DATA_DIR,
        seed_sql_path=SEED_SQL_PATH,
        gdrive_folder_id=GDRIVE_FOLDER_ID,
        normalizers=NORMALIZERS,
    )


# ----------------------------- Телеметрия и статистика (делегировано в krafen_app) -----------------------------

_NOINDEX_PAGES = {"admin.html", "tasks.html", "404.html"}
_fmt_short_day_ru = _analytics_svc_mod.fmt_short_day_ru
IPINFO_URL_TEMPLATE = config.IPINFO_URL_TEMPLATE
IPINFO_MAX_AGE_SEC = config.IPINFO_MAX_AGE_SEC
IPINFO_CHECK_SEC = config.IPINFO_CHECK_SEC


@contextlib.contextmanager
def analytics_db_connect():
    with sqlite_connect(ANALYTICS_DB_PATH, restrict_permissions=True) as conn:
        yield conn


def init_analytics_db() -> None:
    _analytics_service.init_storage()


def read_vod_overrides() -> dict[str, dict[str, Any]]:
    return _kv_repo.read_vod_overrides()


def write_vod_overrides(overrides: dict[str, dict[str, Any]]) -> None:
    _kv_repo.write_vod_overrides(overrides)


def _visitor_daily_hash(day: str, ip: str, ua: str) -> str:
    return _analytics_svc_mod.visitor_daily_hash(day, ip, ua, get_secret_key())


def _classify_user_agent(ua: str) -> tuple[str, str, str]:
    return _analytics_svc_mod.classify_user_agent(ua)


def _classify_referrer(ref: str, self_host: str) -> str:
    return _analytics_svc_mod.classify_referrer(ref, self_host, PUBLIC_ORIGIN)


def _geo_mask(message: str) -> str:
    return _geoip_service.mask_message(message)


def _geo_log(message: str) -> None:
    _geoip_service.log(message)


def _geo_note_connection(request: Request) -> None:
    peer = request.client.host if request.client else ""
    _geoip_service.note_connection(
        trusted_proxy=_is_trusted_proxy_peer(request),
        peer_host=peer,
        headers=request.headers,
    )


def geo_status() -> dict[str, Any]:
    return _geoip_service.status()


def _geo_startup_warnings() -> None:
    _geoip_service.startup_warnings()


def _ipinfo_get_reader() -> Any:
    return _geoip_service.get_reader()


def _ipinfo_download_once() -> bool:
    return _geoip_service.download_once()


def _ipinfo_needs_update() -> bool:
    return _geoip_service.needs_update()


def _start_ipinfo_updater() -> None:
    _geoip_service.start_updater()


def _country_from_ip_db(ip: str) -> str:
    return _geoip_service.country_from_ip_db(ip)


def _classify_country(request: Request, ip: str) -> str:
    peer = request.client.host if request.client else ""
    return _geoip_service.classify_country(
        ip=ip,
        trusted_proxy=_is_trusted_proxy_peer(request),
        peer_host=peer,
        headers=request.headers,
    )


def record_vod_stream_bytes(vod_id: str, byte_count: int) -> None:
    _analytics_service.record_vod_stream_bytes(vod_id, byte_count)


def record_request_telemetry(
    request: Request,
    status_code: int,
    latency_ms: float,
    resp_bytes: int,
) -> None:
    _analytics_service.record_request_telemetry(request, status_code, latency_ms, resp_bytes)


def log_admin_event(request: Request | None, action: str, status: str = "ok", detail: str = "") -> None:
    _analytics_service.log_admin_event(request, action, status, detail)


def flush_analytics_buffer() -> None:
    _analytics_service.flush_buffer()


def _start_analytics_flusher() -> None:
    _analytics_service.start_flusher()


_MAX_BODY_DEFAULT = 1_048_576  # 1 МБ для прочих state-changing запросов
_MAX_BODY_COLLECTION = 8_388_608  # 8 МБ: 500 записей с рецензиями до 5000 символов
_MAX_BODY_ADMIN = 8_192        # 8 КБ для /api/admin*
_MAX_BODY_RESTORE = 16_777_216  # 16 МБ для импорта JSON-бэкапа всех коллекций
_MAX_BODY_THUMB = 524_288      # 512 КБ для JPEG-превью


class _PayloadTooLargeError(Exception):
    pass


_COLLECTION_PUT_PATHS = frozenset(f"/api/{_name}" for _name in LIST_SPECS)


def _max_body_bytes_for_path(path: str) -> int:
    if path in ("/api/admin/restore", "/api/admin/import-list"):
        return _MAX_BODY_RESTORE
    if path.startswith("/api/admin"):
        return _MAX_BODY_ADMIN
    if path in _COLLECTION_PUT_PATHS:
        return _MAX_BODY_COLLECTION
    if path.startswith("/api/vods/") and path.endswith("/thumb"):
        return _MAX_BODY_THUMB
    return _MAX_BODY_DEFAULT


def _accepts_gzip(request: Request) -> bool:
    enc = (request.headers.get("accept-encoding") or "").lower()
    return "gzip" in enc


_GZIPPABLE_CONTENT_TYPES = (
    "application/json",
    "application/x-ndjson",
    "text/html",
    "text/css",
    "application/javascript",
    "text/javascript",
    "image/svg+xml",
    "application/xml",
    "text/plain",
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    # При запуске через main() или ASGI lifespan хранилище уже инициализировано явно.
    # Барьер ниже сохраняет совместимость с TestClient(app) без context-manager lifespan.
    ensure_storage_initialized()
    is_https = is_https_request(request)
    allow_frame = _is_e2b_preview_request(request)
    hdrs = security_headers(is_https=is_https, allow_frame=allow_frame)

    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        max_bytes = _max_body_bytes_for_path(request.url.path)
        cl_raw = (request.headers.get("content-length") or "").strip()
        if cl_raw:
            try:
                if int(cl_raw) > max_bytes:
                    resp = j({"error": "payload_too_large"}, 413)
                    for k, v in hdrs.items():
                        resp.headers.setdefault(k, v)
                    return resp
            except ValueError:
                resp = j({"error": "invalid_content_length"}, 400)
                for k, v in hdrs.items():
                    resp.headers.setdefault(k, v)
                return resp

        orig_receive = request._receive
        seen_bytes = 0

        async def _limited_receive():
            nonlocal seen_bytes
            msg = await orig_receive()
            if msg.get("type") == "http.request":
                seen_bytes += len(msg.get("body") or b"")
                if seen_bytes > max_bytes:
                    raise _PayloadTooLargeError()
            return msg

        request._receive = _limited_receive

    t0 = time.perf_counter()
    try:
        response = await call_next(request)
    except _PayloadTooLargeError:
        response = j({"error": "payload_too_large"}, 413)
    latency_ms = (time.perf_counter() - t0) * 1000.0

    # Скользящая сессия: активный пользователь не разлогинивается. Cookie обновляем
    # не чаще раза в сутки и только для успешных ответов без собственного Set-Cookie.
    if (
        getattr(response, "status_code", 0) == 200
        and request.method in ("GET", "HEAD")
        and "set-cookie" not in response.headers
    ):
        for _profile, _spec in PROFILES.items():
            _token = request.cookies.get(_spec["cookie"])
            if not verify_session(_token, _profile):
                continue
            if not session_needs_renewal(_token, _profile):
                break
            response.headers["Set-Cookie"] = cookie_header(
                request, _spec["cookie"], create_session(_profile), SESSION_TTL_SECONDS
            )
            break

    for key, value in hdrs.items():
        response.headers.setdefault(key, value)

    handle_http_telemetry(request, response, latency_ms, _analytics_service)

    return response


# ----------------------------- API коллекций и админки -----------------------------


def make_get_list(name: str):
    def endpoint(request: Request) -> JSONResponse:
        try:
            profile = request_profile(request)
            state = read_list(name, owner=profile)
            response = j({"items": state["items"], "revision": state["revision"], "profile": profile})
        except Exception:
            response = j({"error": "storage_error", "items": [], "revision": 0}, 500)
        response.headers["X-Robots-Tag"] = "noindex"
        return response

    endpoint.__name__ = f"get_{name}"
    return endpoint


def make_put_list(name: str):
    def endpoint(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        profile = request_profile(request)
        require_admin(request, profile)
        rate_limit(request, f"write_{name}", 60, 60)
        try:
            revision = int(body.get("revision"))
        except Exception:
            revision = -1
        if revision < 0:
            state = read_list(name, use_cache=False, owner=profile)
            return j({"error": "revision_required", "items": state["items"], "revision": state["revision"]}, 409)
        raw_items = body.get("items")
        if not isinstance(raw_items, list):
            state = read_list(name, use_cache=False, owner=profile)
            return j({"error": "items_required", "items": state["items"], "revision": state["revision"]}, 400)
        ok, next_state = _collections_service.save_raw_list(name, revision, raw_items, owner=profile)
        if not ok:
            return j({"error": "revision_conflict", "items": next_state["items"], "revision": next_state["revision"]}, 409)
        log_admin_event(request, f"save_{name}", "ok", f"items={len(next_state['items'])}, rev={next_state['revision']}, {profile}")
        return j({"ok": True, "items": next_state["items"], "revision": next_state["revision"]})

    endpoint.__name__ = f"put_{name}"
    return endpoint


app.include_router(
    create_collections_router(
        _collections_service,
        list_specs=LIST_SPECS,
        request_profile=request_profile,
        require_same_origin=require_same_origin,
        require_admin=require_admin,
        rate_limit=rate_limit,
        log_admin_event=log_admin_event,
        json_response=j,
    )
)
app.include_router(
    create_analytics_router(
        _analytics_service,
        wrapped_service=_wrapped_service,
        request_profile=request_profile,
        json_response=j,
    )
)
app.include_router(
    create_admin_router(
        _admin_service,
        _backup_service,
        suggestions_service=_suggestions_service,
        list_import_service=_list_import_service,
        auth_repo=_kv_repo,
        request_profile=request_profile,
        require_same_origin=require_same_origin,
        require_admin=require_admin,
        verify_session=verify_session,
        create_session=create_session,
        revoke_session=revoke_session,
        cookie_header=cookie_header,
        rate_limit=rate_limit,
        check_failed_login_guard=_check_admin_failed_login_guard,
        record_failed_login=_record_admin_failed_login,
        log_admin_event=log_admin_event,
        json_response=j,
        profile_passwords_provider=lambda: PROFILE_PASSWORDS,
        session_ttl_provider=lambda: SESSION_TTL_SECONDS,
        server_started_at=_SERVER_STARTED_AT,
        perform_update_fn=perform_github_update,
        reexec_fn=_reexec_current_process,
    )
)


def get_wrapped_stats(owner: str = "krafen", target_year: str = "all") -> dict[str, Any]:
    return _wrapped_service.get_wrapped_stats(owner=owner, target_year=target_year)


@app.get("/api/health")
def health() -> JSONResponse:
    return j({"ok": True})


_dir_usage_stats = _admin_svc_mod.dir_usage_stats
_file_size_safe = _admin_svc_mod.file_size_safe
_process_rss_bytes = _admin_svc_mod.process_rss_bytes


_drive_sync_failures = 0


def _send_telegram_admin_message(text_msg: str) -> tuple[bool, str]:
    return _notifications.send_message(text_msg)


def _maybe_send_admin_tg_alert(kind: str, text_msg: str, cooldown_s: float = 3600.0) -> bool:
    return _notifications.maybe_send_alert(kind, text_msg, cooldown_s=cooldown_s)


def _record_5xx_for_alerts(status_code: int, path: str) -> None:
    _notifications.record_5xx(status_code, path)


def _check_vps_disk_alert() -> None:
    _notifications.check_vps_health(
        data_dir=DATA_DIR,
        alert_min_free_gb=ALERT_MIN_FREE_GB,
        recorder_channel=RECORDER_CHANNEL,
        recorder_heartbeat=kv_get("recorder_heartbeat"),
    )


_next_msk_midnight = _backup_svc_mod.next_msk_midnight


def _start_daily_tg_backup_scheduler() -> None:
    _backup_service.start_daily_tg_backup_scheduler()


def _build_full_server_backup_zip() -> bytes:
    return _backup_service.build_full_server_backup_zip()


_build_sqlite_backup_zip = _build_full_server_backup_zip


def _send_telegram_backup_zip() -> tuple[bool, str]:
    return _backup_service.send_telegram_backup_zip()


def _start_health_alert_poller() -> None:
    _notifications.start_health_alert_poller(_check_vps_disk_alert, interval_s=600.0, initial_delay_s=30.0)


_is_safe_public_http_url = _url_safety_mod.is_safe_public_http_url
_unwrap_checkable_url = _url_safety_mod.unwrap_checkable_url
_check_single_external_url = _url_safety_mod.check_single_external_url


def _require_recorder_auth(request: Request) -> None:
    _session_mgr.require_recorder_auth(request, RECORDER_TOKEN)


@app.post("/api/recorder/heartbeat")
def recorder_heartbeat(request: Request, body: dict[str, Any]) -> JSONResponse:
    rate_limit(request, "rec_hb", 30, 60)
    _require_recorder_auth(request)
    channel = _normalize_push_channel(body.get("channel") or RECORDER_CHANNEL)
    try:
        free_gb = round(max(0.0, float(body.get("free_gb") or 0.0)), 2)
    except (TypeError, ValueError):
        free_gb = 0.0
    payload = {
        "channel": channel,
        "hostname": text(body.get("hostname"), 80),
        "state": text(body.get("state"), 32) or "idle",
        "detail": text(body.get("detail"), 180),
        "active_vod_id": text(body.get("active_vod_id"), 160),
        "free_gb": free_gb,
        "ts": time.time(),
    }
    kv_set("recorder_heartbeat", payload)
    if 0.0 < free_gb < ALERT_MIN_FREE_GB:
        _maybe_send_admin_tg_alert(
            "home_low_disk",
            f"[krafen.me] На домашнем ПК рекордера (@{channel}) осталось {free_gb:.1f} ГБ",
            cooldown_s=21600.0,
        )
    return j({"ok": True})


@app.post("/api/recorder/vod-ready")
def recorder_vod_ready(request: Request, body: dict[str, Any]) -> JSONResponse:
    rate_limit(request, "rec_vod_ready", 12, 60)
    _require_recorder_auth(request)
    vod_id = text(body.get("vod_id"), 160)
    if not safe_name(vod_id):
        return j({"error": "invalid_vod_id"}, 400)
    channel = _normalize_push_channel(body.get("channel") or RECORDER_CHANNEL)
    title = text(body.get("title"), 240) or vod_id
    if GDRIVE_FOLDER_ID:
        threading.Thread(
            target=lambda: maybe_sync_drive_vods(force=True),
            name="vod-ready-sync",
            daemon=True,
        ).start()
    last_notified = str(kv_get("last_vod_ready_push_id") or "")
    push_res = {"sent": 0, "failed": 0, "removed": 0}
    if last_notified != vod_id:
        kv_set("last_vod_ready_push_id", vod_id)
        push_res = send_stream_push_notifications(
            channel=channel,
            title=f"{channel}: запись стрима готова",
            body_text=title[:140],
            url=f"/danonsha?vod={quote(vod_id, safe='')}",
        )
    return j({"ok": True, "vod_id": vod_id, "push": push_res})


_parse_import_rows = _list_import_mod.parse_import_rows
_LOG_REDACT_RE = _admin_svc_mod.LOG_REDACT_RE


# ----------------------------- Поиск (TMDB / Shikimori / IGDB) -----------------------------


def tmdb_poster(path: Any) -> str | None:
    value = text(path, 120)
    return f"{TMDB_IMAGE_BASE}{value}" if re.fullmatch(r"/[A-Za-z0-9_.-]+", value) else None


def igdb_cover(image_id: Any) -> str | None:
    value = text(image_id, 80)
    return f"https://images.igdb.com/igdb/image/upload/t_cover_big/{value}.jpg" if re.fullmatch(r"[A-Za-z0-9_-]+", value) else None


def search_tmdb(query: str, item_type: str) -> JSONResponse:
    if not TMDB_ACCESS_TOKEN and not TMDB_API_KEY:
        return j({"error": "tmdb_key_missing"}, 503)
    endpoint = "/3/search/tv" if item_type == "series" else "/3/search/movie"
    params: dict[str, Any] = {"query": query, "language": "ru-RU", "include_adult": "false", "page": 1}
    headers = {"Accept": "application/json"}
    if TMDB_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_ACCESS_TOKEN.removeprefix('Bearer ')}"
    else:
        params["api_key"] = TMDB_API_KEY
    try:
        res = requests.get(f"{TMDB_BASE}{endpoint}", params=params, headers=headers, timeout=15)
        data = res.json() if res.content else {}
        if not res.ok:
            return j({"error": "tmdb_unavailable"}, 502)
        results = []
        for item in (data.get("results") or [])[:10]:
            localized = text(item.get("name") if item_type == "series" else item.get("title"))
            original = text(item.get("original_name") if item_type == "series" else item.get("original_title")) or localized
            if not original:
                continue
            results.append(
                {
                    "id": f"tmdb_{'tv' if item_type == 'series' else 'movie'}_{text(item.get('id'), 40)}",
                    "title": original,
                    "titleRu": localized if localized and localized != original else None,
                    "year": year_from(item.get("first_air_date") if item_type == "series" else item.get("release_date")),
                    "type": item_type,
                    "poster": clean_url(tmdb_poster(item.get("poster_path"))),
                }
            )
        return j({"results": results})
    except Exception:
        return j({"error": "tmdb_unavailable"}, 502)


def search_shikimori(query: str) -> JSONResponse:
    try:
        res = requests.get(
            f"{SHIKIMORI_BASE}/api/animes",
            params={"search": query, "limit": 10, "order": "popularity"},
            headers={"Accept": "application/json", "User-Agent": "krafen-site/2.0"},
            timeout=15,
        )
        data = res.json() if res.content else []
        if not res.ok or not isinstance(data, list):
            return j({"error": "shikimori_unavailable"}, 502)
        results = []
        for item in data:
            item_id = text(item.get("id"), 40)
            title = text(item.get("name"))
            if not item_id or not title:
                continue
            image = item.get("image") if isinstance(item.get("image"), dict) else {}
            original = text(image.get("original"), 300)
            poster_url = None
            if original:
                poster_url = clean_url(original if original.startswith("https://") else f"{SHIKIMORI_BASE}{original}")
            results.append(
                {
                    "id": f"sh_{item_id}",
                    "title": title,
                    "titleRu": text(item.get("russian")) or None,
                    "year": year_from(item.get("aired_on")),
                    "type": "anime",
                    "poster": poster_url,
                }
            )
        return j({"results": results})
    except Exception:
        return j({"error": "shikimori_unavailable"}, 502)


@app.get("/api/search")
def search(request: Request, q: str = "", type: str = "") -> JSONResponse:
    rate_limit(request, "search", 60, 60)
    query = text(q, 80)
    item_type = text(type, 20)
    if len(query) < 2:
        return j({"results": []})
    if item_type == "anime":
        return search_shikimori(query)
    if item_type in {"movie", "series"}:
        return search_tmdb(query, item_type)
    return j({"error": "invalid_type"}, 400)


def get_igdb_token(force_refresh: bool = False) -> str:
    global _igdb_token
    if IGDB_ACCESS_TOKEN:
        return IGDB_ACCESS_TOKEN.removeprefix("Bearer ")
    if not force_refresh and _igdb_token.get("access_token") and _igdb_token.get("expires_at", 0) > time.time() + 60:
        return _igdb_token["access_token"]
    if not IGDB_CLIENT_ID or not IGDB_CLIENT_SECRET:
        return ""
    res = requests.post(
        TWITCH_TOKEN_URL,
        data={
            "client_id": IGDB_CLIENT_ID,
            "client_secret": IGDB_CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=15,
    )
    data = res.json() if res.content else {}
    if not res.ok or not data.get("access_token"):
        return ""
    expires_in = int(data.get("expires_in") or 3600)
    _igdb_token = {"access_token": data["access_token"], "expires_at": time.time() + expires_in - 300}
    return data["access_token"]


def search_igdb(query: str) -> JSONResponse:
    client_id = IGDB_CLIENT_ID
    if not client_id or (not IGDB_ACCESS_TOKEN and not IGDB_CLIENT_SECRET):
        return j({"error": "igdb_key_missing"}, 503)
    try:
        token = get_igdb_token()
        if not token:
            return j({"error": "igdb_unavailable"}, 502)
        safe_query = text(query, 80).replace("\\", "\\\\").replace('"', '\\"')
        body = (
            "fields name,cover.image_id,genres.name,platforms.abbreviation,platforms.name,first_release_date,category; "
            f'search "{safe_query}"; where version_parent = null; limit 10;'
        )
        res = requests.post(
            f"{IGDB_BASE}/games",
            data=body,
            headers={"Accept": "application/json", "Client-ID": client_id, "Authorization": f"Bearer {token}"},
            timeout=15,
        )
        if res.status_code == 401 and not IGDB_ACCESS_TOKEN:
            token = get_igdb_token(force_refresh=True)
            if token:
                res = requests.post(
                    f"{IGDB_BASE}/games",
                    data=body,
                    headers={"Accept": "application/json", "Client-ID": client_id, "Authorization": f"Bearer {token}"},
                    timeout=15,
                )
        data = res.json() if res.content else []
        if not res.ok or not isinstance(data, list):
            return j({"error": "igdb_unavailable"}, 502)
        results = []
        for item in data:
            platforms = [
                text((p or {}).get("abbreviation") or (p or {}).get("name"), 24)
                for p in (item.get("platforms") or [])
                if isinstance(p, dict)
            ]
            genres = [text((g or {}).get("name"), 28) for g in (item.get("genres") or []) if isinstance(g, dict)]
            cover = item.get("cover") if isinstance(item.get("cover"), dict) else {}
            raw_id = text(item.get("id"), 40)
            title = text(item.get("name"), 180)
            if not raw_id or not title:
                continue
            results.append(
                {
                    "id": f"igdb_{raw_id}",
                    "igdbId": int(raw_id) if raw_id.isdigit() else None,
                    "title": title,
                    "year": year_from_unix(item.get("first_release_date")),
                    "type": "game",
                    "cover": igdb_cover(cover.get("image_id")),
                    "genres": [value for value in genres if value][:3],
                    "platforms": [value for value in platforms if value][:4],
                    "category": int(item.get("category") or 0),
                }
            )
        return j({"results": results})
    except Exception:
        return j({"error": "igdb_unavailable"}, 502)


@app.get("/api/game-search")
def game_search(request: Request, q: str = "") -> JSONResponse:
    rate_limit(request, "game_search", 60, 60)
    query = text(q, 80)
    if len(query) < 2:
        return j({"results": []})
    return search_igdb(query)


# ----------------------------- Музыка (Spotify + Last.fm) -----------------------------


def _parse_lastfm_track_item(raw_track: Any) -> dict[str, Any] | None:
    if not isinstance(raw_track, dict):
        return None
    artist = raw_track.get("artist") if isinstance(raw_track.get("artist"), dict) else {}
    album = raw_track.get("album") if isinstance(raw_track.get("album"), dict) else {}
    images = raw_track.get("image") if isinstance(raw_track.get("image"), list) else []
    image = None
    for image_item in reversed(images):
        if isinstance(image_item, dict) and image_item.get("#text"):
            image = clean_url(image_item.get("#text"))
            break
    attrs = raw_track.get("@attr") if isinstance(raw_track.get("@attr"), dict) else {}
    date_obj = raw_track.get("date") if isinstance(raw_track.get("date"), dict) else {}
    return {
        "name": text(raw_track.get("name"), 200),
        "artist": text(artist.get("#text"), 200),
        "album": text(album.get("#text"), 200),
        "image": image,
        "url": clean_url(raw_track.get("url")),
        "nowPlaying": attrs.get("nowplaying") == "true",
        "playedAt": _safe_int(date_obj.get("uts"), 0),
    }


@app.get("/api/lastfm")
def lastfm(request: Request) -> JSONResponse:
    rate_limit(request, "lastfm", 60, 60)
    if not LASTFM_API_KEY or not LASTFM_USER:
        return j({"error": "lastfm_key_missing"}, 503)

    hit = cached_api_get("lastfm")
    if hit:
        return j(hit[1], hit[0])

    try:
        res = requests.get(
            LASTFM_API_BASE,
            params={
                "method": "user.getrecenttracks",
                "user": LASTFM_USER,
                "api_key": LASTFM_API_KEY,
                "format": "json",
                "limit": 8,
            },
            timeout=15,
        )
        data = res.json() if res.content else {}
        if not res.ok or data.get("error"):
            return j({"error": "lastfm_unavailable"}, 502)
        recent = data.get("recenttracks") if isinstance(data.get("recenttracks"), dict) else {}
        raw_list = recent.get("track")
        items_raw = raw_list if isinstance(raw_list, list) else ([raw_list] if isinstance(raw_list, dict) else [])
        parsed_tracks = [t for t in (_parse_lastfm_track_item(x) for x in items_raw[:8]) if t and t.get("name")]
        track = parsed_tracks[0] if parsed_tracks else None
        history = parsed_tracks[1:7] if len(parsed_tracks) > 1 else []
        payload = {"track": track, "recent": history}
        cached_api_set("lastfm", 5.0, 200, payload)
        return j(payload)
    except Exception:
        return j({"error": "lastfm_unavailable"}, 502)


def spotify_basic_auth() -> str:
    raw = f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def request_origin(request: Request) -> str:
    if PUBLIC_ORIGIN:
        return PUBLIC_ORIGIN
    proto = "https" if is_https_request(request) else "http"
    host = _effective_request_host(request)
    return f"{proto}://{host}"


def spotify_callback_url(request: Request) -> str:
    return f"{request_origin(request)}/api/spotify/callback"


@app.get("/api/spotify/auth")
def spotify_auth(request: Request):
    require_admin(request, DEFAULT_PROFILE)
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return j({"error": "spotify_credentials_missing"}, 503)
    state = b64url(secrets.token_bytes(18))
    callback = spotify_callback_url(request)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": SPOTIFY_CLIENT_ID,
            "redirect_uri": callback,
            "scope": "user-read-playback-state user-read-recently-played",
            "state": state,
        }
    )
    response = RedirectResponse(f"{SPOTIFY_AUTH_URL}?{query}", status_code=302)
    response.headers["Set-Cookie"] = cookie_header(request, SPOTIFY_STATE_COOKIE, state, 600, "/api/spotify/callback")
    return response


@app.get("/api/spotify/callback")
def spotify_callback(request: Request, state: str = "", code: str = "", error: str = "") -> Response:
    cookie_state = request.cookies.get(SPOTIFY_STATE_COOKIE, "")
    clear_cookie = cookie_header(request, SPOTIFY_STATE_COOKIE, "", 0, "/api/spotify/callback")
    if not cookie_state or not state or not constant_time_equal(cookie_state, state):
        return PlainTextResponse(
            "Проверка состояния авторизации Spotify не прошла. Вернитесь на сайт и попробуйте снова.",
            status_code=400,
            headers={"Set-Cookie": clear_cookie},
        )
    if error:
        response = RedirectResponse("/?spotify=error", status_code=303)
        response.headers["Set-Cookie"] = clear_cookie
        return response
    if not code or not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return PlainTextResponse("Не заданы SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET.", status_code=503, headers={"Set-Cookie": clear_cookie})
    try:
        res = requests.post(
            SPOTIFY_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": spotify_callback_url(request),
            },
            headers={"Authorization": spotify_basic_auth(), "Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        data = res.json() if res.content else {}
        if not res.ok or not data.get("refresh_token"):
            return PlainTextResponse(
                "Не удалось подключить Spotify. Проверьте Redirect URI и секреты в .env.",
                status_code=502,
                headers={"Set-Cookie": clear_cookie},
            )
        tokens = read_tokens()
        tokens["spotify_refresh_token"] = data["refresh_token"]
        tokens["spotify_access_token"] = {
            "access_token": data["access_token"],
            "expires_at": time.time() + int(data.get("expires_in") or 3600),
        }
        write_tokens(tokens)
        response = RedirectResponse("/?spotify=connected", status_code=303)
        response.headers["Set-Cookie"] = clear_cookie
        return response
    except Exception:
        return PlainTextResponse(
            "Ошибка соединения при подключении Spotify.",
            status_code=502,
            headers={"Set-Cookie": clear_cookie},
        )


def get_spotify_access_token(force_refresh: bool = False) -> str:
    tokens = read_tokens()
    cached = tokens.get("spotify_access_token") if isinstance(tokens.get("spotify_access_token"), dict) else None
    if not force_refresh and cached and cached.get("access_token") and int(cached.get("expires_at") or 0) > time.time() + 60:
        return cached["access_token"]
    refresh_token = text(tokens.get("spotify_refresh_token"), 4000)
    if not refresh_token or not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return ""
    res = requests.post(
        SPOTIFY_TOKEN_URL,
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        headers={
            "Authorization": spotify_basic_auth(),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=15,
    )
    data = res.json() if res.content else {}
    if not res.ok or not data.get("access_token"):
        return ""
    if data.get("refresh_token"):
        tokens["spotify_refresh_token"] = data["refresh_token"]
    tokens["spotify_access_token"] = {
        "access_token": data["access_token"],
        "expires_at": time.time() + int(data.get("expires_in") or 3600),
    }
    write_tokens(tokens)
    return data["access_token"]


def _parse_spotify_track_item(
    item: Any,
    *,
    now_playing: bool = False,
    current_playback: bool = False,
    progress_ms: Any = None,
    played_at_iso: Any = None,
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    artists = item.get("artists") if isinstance(item.get("artists"), list) else []
    images = album.get("images") if isinstance(album.get("images"), list) else []
    ext_urls = item.get("external_urls") if isinstance(item.get("external_urls"), dict) else {}
    played_ts = 0
    if isinstance(played_at_iso, str) and played_at_iso:
        with contextlib.suppress(ValueError):
            played_ts = int(datetime.fromisoformat(played_at_iso.replace("Z", "+00:00")).timestamp())
    return {
        "name": text(item.get("name"), 200),
        "artist": text(", ".join(a.get("name") for a in artists if isinstance(a, dict) and a.get("name")), 200),
        "album": text(album.get("name"), 200),
        "image": clean_url(images[0].get("url")) if images and isinstance(images[0], dict) else None,
        "url": clean_url(ext_urls.get("spotify")),
        "nowPlaying": now_playing,
        "currentPlayback": current_playback,
        "progressMs": progress_ms,
        "durationMs": item.get("duration_ms"),
        "playedAt": played_ts,
    }


def _get_spotify_recent_tracks(token: str) -> list[dict[str, Any]]:
    hit = cached_api_get("spotify_recent")
    if hit and isinstance(hit[1], list):
        return hit[1]
    if not token:
        return []
    try:
        recent_res = requests.get(
            f"{SPOTIFY_API_BASE}/me/player/recently-played?limit=7",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        if not recent_res.ok:
            return []
        recent = recent_res.json() if recent_res.content else {}
        items = recent.get("items") if isinstance(recent.get("items"), list) else []
        parsed: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            tr = _parse_spotify_track_item(
                entry.get("track"),
                now_playing=False,
                current_playback=False,
                played_at_iso=entry.get("played_at"),
            )
            if tr and tr.get("name"):
                parsed.append(tr)
        cached_api_set("spotify_recent", 60.0, 200, parsed)
        return parsed
    except Exception:
        return []


@app.get("/api/spotify")
def spotify(request: Request) -> JSONResponse:
    rate_limit(request, "spotify", 60, 60)

    hit = cached_api_get("spotify")
    if hit:
        return j(hit[1], hit[0])

    try:
        token = get_spotify_access_token()
    except Exception:
        token = ""
    if not token:
        return j({"error": "spotify_not_connected"}, 503)

    try:
        res = requests.get(f"{SPOTIFY_API_BASE}/me/player", headers={"Authorization": f"Bearer {token}"}, timeout=15)
        if res.status_code == 401:
            token = get_spotify_access_token(force_refresh=True)
            if token:
                res = requests.get(f"{SPOTIFY_API_BASE}/me/player", headers={"Authorization": f"Bearer {token}"}, timeout=15)

        item = None
        now_playing = False
        current_playback = False
        progress_ms = None
        recent_tracks: list[dict[str, Any]] = []
        if res.status_code == 200:
            data = res.json() if res.content else {}
            item = data.get("item") if isinstance(data.get("item"), dict) else None
            now_playing = bool(data.get("is_playing"))
            current_playback = bool(item)
            progress_ms = data.get("progress_ms")
            recent_tracks = _get_spotify_recent_tracks(token)
        elif res.status_code == 204:
            recent_tracks = _get_spotify_recent_tracks(token)
            if recent_tracks:
                track_top = recent_tracks[0]
                history = recent_tracks[1:7]
                payload = {"track": track_top, "recent": history}
                cached_api_set("spotify", 3.0, 200, payload)
                return j(payload)
            recent_res = requests.get(
                f"{SPOTIFY_API_BASE}/me/player/recently-played?limit=7",
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
            )
            recent = recent_res.json() if recent_res.content else {}
            if not recent_res.ok:
                return j({"error": "spotify_recently_played_http_error", "status": recent_res.status_code}, 502)
            items = recent.get("items") if isinstance(recent.get("items"), list) else []
            item = items[0].get("track") if items and isinstance(items[0], dict) and isinstance(items[0].get("track"), dict) else None
        else:
            err = "spotify_reauthorization_required" if res.status_code == 401 else "spotify_playback_http_error"
            return j({"error": err, "status": res.status_code}, 502)

        track = _parse_spotify_track_item(
            item,
            now_playing=now_playing,
            current_playback=current_playback,
            progress_ms=progress_ms,
        )
        history = [
            t
            for t in recent_tracks
            if not track or (t.get("name"), t.get("artist")) != (track.get("name"), track.get("artist"))
        ][:6]
        payload = {"track": track, "recent": history}
        cached_api_set("spotify", 3.0, 200, payload)
        return j(payload)
    except Exception:
        return j({"error": "spotify_failed"}, 502)


# ----------------------------- Twitch & Discord -----------------------------


def twitch_app_token(force_refresh: bool = False) -> str:
    global _twitch_token
    if not force_refresh and _twitch_token.get("token") and _twitch_token.get("expires_at", 0) > time.time() + 60:
        return _twitch_token["token"]
    res = requests.post(
        TWITCH_TOKEN_URL,
        data={
            "client_id": TWITCH_CLIENT_ID,
            "client_secret": TWITCH_CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=15,
    )
    data = res.json() if res.content else {}
    if not res.ok or not data.get("access_token"):
        raise RuntimeError("twitch_token_failed")
    _twitch_token = {"token": data["access_token"], "expires_at": time.time() + int(data.get("expires_in") or 3600)}
    return data["access_token"]


def helix(path: str, **params: Any) -> list[dict[str, Any]]:
    token = twitch_app_token()
    res = requests.get(
        f"https://api.twitch.tv/helix{path}",
        params=params,
        headers={"Client-ID": TWITCH_CLIENT_ID, "Authorization": f"Bearer {token}"},
        timeout=15,
    )
    if res.status_code == 401:
        token = twitch_app_token(force_refresh=True)
        res = requests.get(
            f"https://api.twitch.tv/helix{path}",
            params=params,
            headers={"Client-ID": TWITCH_CLIENT_ID, "Authorization": f"Bearer {token}"},
            timeout=15,
        )
    if not res.ok:
        raise RuntimeError(f"twitch_http_{res.status_code}")
    data = res.json() if res.content else {}
    return data.get("data") if isinstance(data.get("data"), list) else []


def twitch_status(login: str) -> tuple[int, dict[str, Any]]:
    if not TWITCH_CLIENT_ID or not TWITCH_CLIENT_SECRET:
        return 503, {"error": "twitch_key_missing"}
    cache_key = f"twitch:{login.lower()}"
    hit = cached_api_get(cache_key)
    if hit:
        return hit
    try:
        users = helix("/users", login=login)
        streams = helix("/streams", user_login=login)
        user = users[0] if users else {}
        stream = streams[0] if streams else None
        payload = {
            "live": bool(stream),
            "login": user.get("login", login),
            "displayName": user.get("display_name", login),
            "description": user.get("description", ""),
            "profileImage": clean_url(user.get("profile_image_url")) or "",
            "viewCount": user.get("view_count", 0),
            "url": f"https://www.twitch.tv/{login}",
            "stream": (
                {
                    "title": stream.get("title"),
                    "gameName": stream.get("game_name"),
                    "viewerCount": stream.get("viewer_count", 0),
                    "startedAt": stream.get("started_at"),
                }
                if stream
                else None
            ),
        }
        cached_api_set(cache_key, 60.0, 200, payload)
        return 200, payload
    except Exception:
        return 502, {"error": "twitch_failed"}


@app.get("/api/twitch")
def twitch(request: Request, login: str = TWITCH_CHANNEL) -> JSONResponse:
    rate_limit(request, "twitch", 60, 60)
    clean_login = re.sub(r"[^A-Za-z0-9_]", "", text(login, 40)) or TWITCH_CHANNEL
    status_code, payload = twitch_status(clean_login)
    return j(payload, status_code)


# ----------------------------- Web Push (уведомления о стриме) -----------------------------

_push_vapid_lock = threading.Lock()
_cached_vapid_pair: tuple[Any, str] | None = None
_twitch_push_poller_started = False


def resolve_vapid_keys() -> tuple[Any, str]:
    global _cached_vapid_pair
    if not _WEBPUSH_AVAILABLE or _VapidCls is None or _crypto_ser is None:
        return None, ""
    with _push_vapid_lock:
        if _cached_vapid_pair is not None:
            return _cached_vapid_pair
        env_priv = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
        env_pub = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
        if env_priv and env_pub:
            try:
                v = (
                    _VapidCls.from_pem(env_priv.encode("utf-8"))
                    if "-----BEGIN" in env_priv
                    else _VapidCls.from_string(env_priv)
                )
                _cached_vapid_pair = (v, env_pub)
                return _cached_vapid_pair
            except Exception:
                pass
        stored = kv_get("vapid_keys")
        if isinstance(stored, dict) and stored.get("private_pem") and stored.get("public_key"):
            try:
                v = _VapidCls.from_pem(str(stored["private_pem"]).encode("utf-8"))
                _cached_vapid_pair = (v, str(stored["public_key"]))
                return _cached_vapid_pair
            except Exception:
                pass
        v = _VapidCls()
        v.generate_keys()
        priv_pem = v.private_pem().decode("utf-8")
        raw_pub = v.public_key.public_bytes(
            encoding=_crypto_ser.Encoding.X962,
            format=_crypto_ser.PublicFormat.UncompressedPoint,
        )
        pub_b64 = b64url(raw_pub)
        kv_set("vapid_keys", {"private_pem": priv_pem, "public_key": pub_b64})
        _cached_vapid_pair = (v, pub_b64)
        return _cached_vapid_pair


_ALLOWED_PUSH_HOSTS = _url_safety_mod.ALLOWED_PUSH_HOSTS
_ALLOWED_PUSH_SUFFIXES = _url_safety_mod.ALLOWED_PUSH_SUFFIXES
_is_safe_push_endpoint = _url_safety_mod.is_safe_push_endpoint


def _normalize_push_channel(raw: Any) -> str:
    allowed = {TWITCH_CHANNEL.lower(), RECORDER_CHANNEL.lower(), "krafen", "danonsha"}
    ch = re.sub(r"[^a-z0-9_]", "", text(raw, 40).lower())
    return ch if ch in allowed else TWITCH_CHANNEL.lower()


def send_stream_push_notifications(channel: str, title: str, body_text: str, url: str) -> dict[str, int]:
    vapid_inst, _ = resolve_vapid_keys()
    if vapid_inst is None or _send_webpush is None:
        return {"sent": 0, "failed": 0, "removed": 0}
    rows = _auth_repo.list_push_subscriptions()
    if not rows:
        return {"sent": 0, "failed": 0, "removed": 0}

    payload = json.dumps(
        {
            "title": title,
            "body": body_text,
            "url": url,
            "icon": "/icon-192.png",
            "badge": "/favicon.png",
            "tag": f"twitch-live-{channel}",
        },
        ensure_ascii=False,
    )
    sent = 0
    failed = 0
    dead_endpoints: list[str] = []
    push_session = requests.Session()
    push_session.max_redirects = 0
    try:
        for r in rows:
            channels = r["channels"]
            if channel != "*" and channel not in channels and "all" not in channels:
                continue
            safe_ep = _is_safe_push_endpoint(r["endpoint"])
            if not safe_ep:
                dead_endpoints.append(r["endpoint"])
                continue
            sub_info = {
                "endpoint": safe_ep,
                "keys": {"p256dh": r["p256dh"], "auth": r["auth"]},
            }
            try:
                _send_webpush(
                    subscription_info=sub_info,
                    data=payload,
                    vapid_private_key=vapid_inst,
                    vapid_claims={"sub": VAPID_SUBJECT},
                    timeout=10,
                    requests_session=push_session,
                )
                sent += 1
            except _WebPushError as exc:
                status = getattr(exc, "status_code", None)
                if status in (404, 410):
                    dead_endpoints.append(r["endpoint"])
                else:
                    failed += 1
            except Exception:
                failed += 1
    finally:
        push_session.close()

    _auth_repo.delete_push_subscriptions(dead_endpoints)
    return {"sent": sent, "failed": failed, "removed": len(dead_endpoints)}


def _start_twitch_push_poller() -> None:
    global _twitch_push_poller_started
    if _twitch_push_poller_started:
        return
    if not _WEBPUSH_AVAILABLE or not TWITCH_CLIENT_ID or not TWITCH_CLIENT_SECRET:
        return
    if os.environ.get("TWITCH_PUSH_POLL", "1").strip() == "0":
        return
    _twitch_push_poller_started = True

    def _poller() -> None:
        channels = list(dict.fromkeys([TWITCH_CHANNEL.lower(), RECORDER_CHANNEL.lower()]))
        while True:
            time.sleep(90)
            try:
                if _auth_repo.count_push_subscriptions() <= 0:
                    continue
                last_notified = kv_get("push_last_notified", {})
                if not isinstance(last_notified, dict):
                    last_notified = {}
                changed = False
                for ch in channels:
                    code, st = twitch_status(ch)
                    if code != 200 or not st.get("live"):
                        continue
                    stream = st.get("stream") if isinstance(st.get("stream"), dict) else {}
                    started_at = text(stream.get("startedAt"), 64)
                    if not started_at or last_notified.get(ch) == started_at:
                        continue
                    # Не отправляем старые стримы (старше 2 часов), если это первый запуск с пустой историей
                    try:
                        st_dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                        if (datetime.now(timezone.utc) - st_dt).total_seconds() > 7200:
                            last_notified[ch] = started_at
                            changed = True
                            continue
                    except Exception:
                        pass
                    disp = text(st.get("displayName"), 80) or ch
                    s_title = text(stream.get("title"), 160) or "Прямой эфир"
                    s_game = text(stream.get("gameName"), 80)
                    body_txt = f"{s_title} · {s_game}" if s_game else s_title
                    dest_url = "/danonsha" if ch == RECORDER_CHANNEL.lower() else "/"
                    res = send_stream_push_notifications(ch, f"{disp} в эфире!", body_txt, dest_url)
                    last_notified[ch] = started_at
                    changed = True
                    print(f"[push] {ch} live -> sent={res['sent']}, failed={res['failed']}", flush=True)
                if changed:
                    kv_set("push_last_notified", last_notified)
            except Exception:
                pass

    threading.Thread(target=_poller, name="twitch-push-poller", daemon=True).start()


@app.get("/api/push/vapid-key")
def api_push_vapid_key() -> JSONResponse:
    _, pub = resolve_vapid_keys()
    return j({"configured": bool(pub), "publicKey": pub}, headers={"Cache-Control": "no-store"})


@app.post("/api/push/status")
def api_push_status(request: Request, body: dict[str, Any]) -> JSONResponse:
    rate_limit(request, "push_status", 60, 60)
    endpoint = _is_safe_push_endpoint(body.get("endpoint"))
    channel = _normalize_push_channel(body.get("channel"))
    if not endpoint:
        return j({"subscribed": False})
    channels = _auth_repo.get_push_subscription_channels(endpoint)
    if channels is None:
        return j({"subscribed": False})
    return j({"subscribed": channel in channels or "all" in channels, "channels": channels})


@app.post("/api/push/subscribe")
def api_push_subscribe(request: Request, body: dict[str, Any]) -> JSONResponse:
    require_same_origin(request)
    rate_limit(request, "push_sub", 20, 60)
    if not _WEBPUSH_AVAILABLE:
        return j({"error": "webpush_unavailable"}, 503)
    sub = body.get("subscription") if isinstance(body.get("subscription"), dict) else {}
    endpoint = _is_safe_push_endpoint(sub.get("endpoint"))
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    p256dh = text(keys.get("p256dh"), 300)
    auth_key = text(keys.get("auth"), 200)
    if not endpoint or not p256dh or not auth_key:
        return j({"error": "invalid_subscription"}, 400)
    channel = _normalize_push_channel(body.get("channel"))
    ok, channels = _auth_repo.subscribe_push(endpoint, p256dh, auth_key, channel, max_subscriptions=5000)
    if not ok:
        return j({"error": "subscriptions_full"}, 503)
    return j({"ok": True, "channels": channels})


@app.post("/api/push/unsubscribe")
def api_push_unsubscribe(request: Request, body: dict[str, Any]) -> JSONResponse:
    require_same_origin(request)
    rate_limit(request, "push_sub", 20, 60)
    endpoint = _is_safe_push_endpoint(body.get("endpoint"))
    if not endpoint:
        return j({"ok": True})
    raw_ch = text(body.get("channel"), 40)
    channel = _normalize_push_channel(raw_ch) if raw_ch else ""
    _auth_repo.unsubscribe_push(endpoint, channel)
    return j({"ok": True})


@app.post("/api/admin/push/test")
def api_admin_push_test(request: Request) -> JSONResponse:
    require_same_origin(request)
    require_admin(request, DEFAULT_PROFILE)
    rate_limit(request, "admin_push_test", 10, 60)
    res = send_stream_push_notifications(
        "*",
        "krafen.me — тестовое уведомление",
        "Web Push уведомления о стримах работают исправно.",
        "/",
    )
    return j({"ok": True, **res})


# ----------------------------- Динамические OG-превью (Pillow) -----------------------------

_og_cache_lock = threading.Lock()
_og_image_cache: dict[str, tuple[float, bytes, str]] = {}
_og_font_cache: dict[tuple[int, bool, bool], Any] = {}


def _og_font(size: int, *, bold: bool = False, mono: bool = False) -> Any:
    key = (size, bold, mono)
    cached = _og_font_cache.get(key)
    if cached is not None:
        return cached
    win_fonts = Path(os.environ.get("WINDIR", "")) / "Fonts" if os.name == "nt" and os.environ.get("WINDIR") else None
    if mono:
        candidates = (
            *((str(win_fonts / ("consolab.ttf" if bold else "consola.ttf")),) if win_fonts else ()),
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
        )
    elif bold:
        candidates = (
            *((str(win_fonts / "segoeuib.ttf"), str(win_fonts / "arialbd.ttf")) if win_fonts else ()),
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        )
    else:
        candidates = (
            *((str(win_fonts / "segoeui.ttf"), str(win_fonts / "arial.ttf")) if win_fonts else ()),
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        )
    font = None
    for path_str in candidates:
        if Path(path_str).is_file():
            try:
                font = _PILFont.truetype(path_str, size)
                break
            except Exception:
                continue
    if font is None:
        try:
            font = _PILFont.load_default(size=size)
        except TypeError:
            font = _PILFont.load_default()
    _og_font_cache[key] = font
    return font


def _og_fit_text(draw: Any, raw: str, font: Any, max_width: int) -> str:
    val = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not val:
        return ""
    if draw.textlength(val, font=font) <= max_width:
        return val
    while len(val) > 1 and draw.textlength(val + "…", font=font) > max_width:
        val = val[:-1]
    return val.rstrip() + "…"


def _og_rounded_thumb(img: Any, size: tuple[int, int], radius: int) -> Any:
    fit = _PILOps.fit(img.convert("RGBA"), size, method=_PILImage.Resampling.LANCZOS)
    mask = _PILImage.new("L", size, 0)
    md = _PILDraw.Draw(mask)
    md.rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    fit.putalpha(mask)
    return fit


def _og_load_img(url: str | None, fallback_path: Path | None) -> Any:
    if url:
        cleaned = clean_url(url)
        if cleaned and _is_allowed_proxy_img_url(cleaned):
            digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]
            for ext in (".jpg", ".webp", ".png", ".gif", ".avif"):
                p = IMG_CACHE_DIR / f"img_{digest}{ext}"
                if p.is_file():
                    try:
                        return _PILImage.open(p).convert("RGBA")
                    except Exception:
                        pass
            if os.environ.get("OG_FETCH_REMOTE", "1").strip() != "0":
                try:
                    res = requests.get(cleaned, timeout=2.0, headers={"User-Agent": "KrafenOG/1.0"})
                    if res.ok and 0 < len(res.content) <= 2_097_152:
                        img = _PILImage.open(io.BytesIO(res.content)).convert("RGBA")
                        ctype = (res.headers.get("content-type") or "").split(";")[0].strip().lower()
                        ext = _SAFE_IMG_MIMES.get(ctype)
                        if ext:
                            with contextlib.suppress(Exception):
                                IMG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                                (IMG_CACHE_DIR / f"img_{digest}{ext}").write_bytes(res.content)
                        return img
                except Exception:
                    pass
    if fallback_path and fallback_path.is_file():
        try:
            return _PILImage.open(fallback_path).convert("RGBA")
        except Exception:
            pass
    return None


def _og_fetch_live_track() -> dict[str, Any] | None:
    hit = cached_api_get("spotify")
    if hit and hit[0] == 200 and isinstance(hit[1], dict) and hit[1].get("track"):
        return hit[1]["track"]
    if os.environ.get("OG_FETCH_REMOTE", "1").strip() == "0":
        return None
    if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
        try:
            token = get_spotify_access_token()
            if token:
                res = requests.get(
                    f"{SPOTIFY_API_BASE}/me/player",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=2.5,
                )
                item = None
                now_playing = False
                if res.status_code == 200 and res.content:
                    data = res.json()
                    item = data.get("item") if isinstance(data.get("item"), dict) else None
                    now_playing = bool(data.get("is_playing"))
                elif res.status_code == 204:
                    rec = requests.get(
                        f"{SPOTIFY_API_BASE}/me/player/recently-played?limit=1",
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=2.5,
                    )
                    if rec.ok and rec.content:
                        items = rec.json().get("items") or []
                        if items and isinstance(items[0], dict):
                            item = items[0].get("track")
                if isinstance(item, dict):
                    album = item.get("album") if isinstance(item.get("album"), dict) else {}
                    images = album.get("images") if isinstance(album.get("images"), list) else []
                    artists = item.get("artists") if isinstance(item.get("artists"), list) else []
                    return {
                        "name": text(item.get("name"), 140),
                        "artist": text(", ".join(a.get("name") for a in artists if isinstance(a, dict) and a.get("name")), 140),
                        "image": clean_url(images[0].get("url")) if images and isinstance(images[0], dict) else None,
                        "nowPlaying": now_playing,
                    }
        except Exception:
            pass
    hit_lfm = cached_api_get("lastfm")
    if hit_lfm and hit_lfm[0] == 200 and isinstance(hit_lfm[1], dict) and hit_lfm[1].get("track"):
        return hit_lfm[1]["track"]
    return None


def _og_collect_context(page: str) -> dict[str, Any]:
    owner = "danonsha" if page == "danonsha" else "krafen"
    counts = {}
    for col in ("watchlist", "gamelist", "setup", "wishlist"):
        try:
            counts[col] = len(read_list(col, use_cache=True, owner=owner).get("items") or [])
        except Exception:
            counts[col] = 0

    twitch_data: dict[str, Any] = {}
    ch = RECORDER_CHANNEL.lower() if page == "danonsha" else TWITCH_CHANNEL.lower()
    if page in {"index", "danonsha"} and TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET:
        hit_tw = cached_api_get(f"twitch:{ch}")
        if hit_tw and hit_tw[0] == 200 and isinstance(hit_tw[1], dict):
            twitch_data = hit_tw[1]
        elif os.environ.get("OG_FETCH_REMOTE", "1").strip() != "0":
            code, st = twitch_status(ch)
            if code == 200 and isinstance(st, dict):
                twitch_data = st

    track = _og_fetch_live_track() if page == "index" else None
    wrapped = get_wrapped_stats(owner=owner, target_year="all") if page in {"wrapped", "danonsha"} else None
    return {
        "page": page,
        "owner": owner,
        "counts": counts,
        "twitch": twitch_data,
        "track": track,
        "wrapped": wrapped,
    }


def generate_og_png(page: str = "index") -> bytes:
    if not _PIL_AVAILABLE:
        fav = ROOT / "favicon.png"
        return fav.read_bytes() if fav.is_file() else b""

    clean_page = page if page in {"index", "watchlist", "gamelist", "setup", "wishlist", "danonsha", "wrapped"} else "index"
    now = time.time()
    with _og_cache_lock:
        hit = _og_image_cache.get(clean_page)
        if hit and hit[0] > now:
            return hit[1]

    ctx = _og_collect_context(clean_page)
    W, H = 1200, 630

    # Фон: глубокий обсидиан с багровым свечением
    canvas = _PILImage.new("RGBA", (W, H), (5, 5, 7, 255))
    glow = _PILImage.new("RGBA", (300, 158), (0, 0, 0, 0))
    gd = _PILDraw.Draw(glow)
    gd.ellipse((-40, -35, 165, 130), fill=(155, 18, 18, 115))
    gd.ellipse((150, 45, 340, 200), fill=(110, 10, 14, 90))
    glow = glow.filter(_PILFilter.GaussianBlur(28)).resize((W, H), _PILImage.Resampling.BILINEAR)
    canvas = _PILImage.alpha_composite(canvas, glow)

    # Полупрозрачные слои рисуем на отдельном overlay и композитим через alpha_composite
    overlay = _PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    od = _PILDraw.Draw(overlay)
    for gx in range(80, W, 80):
        od.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 9), width=1)
    for gy in range(80, H, 80):
        od.line([(0, gy), (W, gy)], fill=(255, 255, 255, 9), width=1)

    card_box = (44, 38, W - 44, H - 38)
    od.rounded_rectangle(card_box, radius=28, fill=(11, 11, 16, 224), outline=(160, 160, 175, 48), width=1)
    od.line([(120, 39), (W - 120, 39)], fill=(163, 19, 19, 185), width=2)
    canvas = _PILImage.alpha_composite(canvas, overlay)

    ui_layer = _PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    ud = _PILDraw.Draw(ui_layer)

    f_mono_sm = _og_font(17, bold=True, mono=True)
    f_mono_xs = _og_font(15, bold=False, mono=True)
    f_title = _og_font(62, bold=True)
    f_sub = _og_font(24, bold=False)
    f_card_title = _og_font(28, bold=True)
    f_card_sub = _og_font(21, bold=False)

    titles = {
        "index": ("krafen", "Личный сайт · музыка · коллекции · эфиры"),
        "danonsha": ("danonsha", "Прямые эфиры Twitch · архив VOD и коллекции"),
        "watchlist": ("Watchlist", "Аниме, фильмы и сериалы с оценками и рецензиями"),
        "gamelist": ("Gamelist", "Библиотека пройденных и активных игр"),
        "setup": ("Setup", "Конфигурация системного блока и периферия"),
        "wishlist": ("Wishlist", "Список желаемых покупок и приоритеты"),
        "wrapped": ("Wrapped", "Хроника и статистика коллекций по годам"),
    }
    main_title, main_sub = titles[clean_page]
    eyebrow = f"KRAFEN.ME // {clean_page.upper()}" if clean_page != "index" else "KRAFEN.ME // PERSONAL SITE"

    # Верхняя строка: eyebrow слева, статус-пилюля справа
    ud.ellipse((88, 79, 98, 89), fill=(163, 19, 19, 255))
    ud.text((112, 74), eyebrow, font=f_mono_sm, fill=(165, 165, 175, 255))

    tw = ctx.get("twitch") or {}
    is_live = bool(tw.get("live"))
    badge_txt = "LIVE ON TWITCH" if is_live else ("TWITCH OFFLINE" if tw else "KRAFEN.ME")
    badge_w = int(ud.textlength(badge_txt, font=f_mono_xs)) + 52
    bx2 = W - 84
    bx1 = bx2 - badge_w
    if is_live:
        ud.rounded_rectangle((bx1, 66, bx2, 102), radius=18, fill=(22, 163, 74, 42), outline=(34, 197, 94, 160), width=1)
        ud.ellipse((bx1 + 16, 79, bx1 + 26, 89), fill=(34, 197, 94, 255))
        ud.text((bx1 + 36, 74), badge_txt, font=f_mono_xs, fill=(213, 255, 236, 255))
    else:
        ud.rounded_rectangle((bx1, 66, bx2, 102), radius=18, fill=(255, 255, 255, 14), outline=(160, 160, 170, 60), width=1)
        ud.ellipse((bx1 + 16, 79, bx1 + 26, 89), fill=(163, 19, 19, 255))
        ud.text((bx1 + 36, 74), badge_txt, font=f_mono_xs, fill=(220, 220, 228, 255))

    # Аватар профиля
    fallback_av = (ROOT / "images" / "danonsha-portrait.png") if clean_page == "danonsha" else (ROOT / "favicon.png")
    if not fallback_av.is_file():
        fallback_av = ROOT / "favicon.png"
    av_img = _og_load_img(tw.get("profileImage"), fallback_av)
    ud.rounded_rectangle((84, 134, 240, 290), radius=30, outline=(163, 19, 19, 185), width=2)

    # Заголовок и подзаголовок
    ud.text((272, 138), main_title, font=f_title, fill=(255, 255, 255, 255))
    ud.text((274, 218), _og_fit_text(ud, main_sub, f_sub, 820), font=f_sub, fill=(175, 175, 185, 255))

    # Плашки статистики коллекций
    cnt = ctx["counts"]
    chips = [
        f"Watchlist · {cnt.get('watchlist', 0)}",
        f"Gamelist · {cnt.get('gamelist', 0)}",
        f"Setup · {cnt.get('setup', 0)}",
        f"Wishlist · {cnt.get('wishlist', 0)}",
    ]
    cx = 274
    cy = 266
    for ch_txt in chips:
        cw = int(ud.textlength(ch_txt, font=f_mono_xs)) + 26
        if cx + cw > W - 84:
            break
        ud.rounded_rectangle((cx, cy, cx + cw, cy + 34), radius=17, fill=(255, 255, 255, 12), outline=(160, 160, 175, 48), width=1)
        ud.text((cx + 13, cy + 8), ch_txt, font=f_mono_xs, fill=(224, 224, 232, 255))
        cx += cw + 10

    # Нижняя динамическая витрина (Live Track / Live Stream / Archive Summary)
    box_y1, box_y2 = 356, 542
    ud.rounded_rectangle((84, box_y1, W - 84, box_y2), radius=22, fill=(255, 255, 255, 10), outline=(255, 255, 255, 34), width=1)

    track = ctx.get("track")
    wr = ctx.get("wrapped") or {}
    wr_sum = wr.get("summary") or {}

    art_to_paste = None
    if clean_page == "index" and isinstance(track, dict) and track.get("name"):
        art_to_paste = _og_load_img(track.get("image"), ROOT / "favicon.png")
        tx = 266
        now_pl = bool(track.get("nowPlaying"))
        eye = "СЕЙЧАС ИГРАЕТ В SPOTIFY" if now_pl else "НЕДАВНО ПРОСЛУШАНО"
        ud.ellipse((tx, box_y1 + 36, tx + 10, box_y1 + 46), fill=(34, 197, 94, 255) if now_pl else (163, 19, 19, 255))
        ud.text((tx + 20, box_y1 + 31), eye, font=f_mono_xs, fill=(210, 210, 220, 255))
        ud.text((tx, box_y1 + 66), _og_fit_text(ud, track.get("name"), f_card_title, 780), font=f_card_title, fill=(255, 255, 255, 255))
        ud.text((tx, box_y1 + 110), _og_fit_text(ud, track.get("artist") or "Spotify / Last.fm", f_card_sub, 780), font=f_card_sub, fill=(165, 165, 175, 255))
    elif is_live:
        stream = tw.get("stream") if isinstance(tw.get("stream"), dict) else {}
        s_title = text(stream.get("title"), 120) or "Прямой эфир"
        s_game = text(stream.get("gameName"), 60)
        s_view = stream.get("viewerCount", 0)
        ud.ellipse((114, box_y1 + 36, 124, box_y1 + 46), fill=(34, 197, 94, 255))
        ud.text((134, box_y1 + 31), f"TWITCH LIVE · @{tw.get('login', clean_page)}", font=f_mono_xs, fill=(213, 255, 236, 255))
        ud.text((114, box_y1 + 66), _og_fit_text(ud, s_title, f_card_title, 940), font=f_card_title, fill=(255, 255, 255, 255))
        meta_line = f"{s_view} зрителей" + (f" · {s_game}" if s_game else "")
        ud.text((114, box_y1 + 112), _og_fit_text(ud, meta_line, f_card_sub, 940), font=f_card_sub, fill=(175, 185, 180, 255))
    else:
        if clean_page == "danonsha":
            eye_lbl = "АРХИВ ЭФИРОВ · GOOGLE DRIVE"
            line1 = f"Записей в архиве: {wr_sum.get('vods_count', 0)} · {wr_sum.get('total_vod_hours', 0)} часов"
            line2 = text(tw.get("description"), 120) or "Трансляции, синхронизированный чат и личные коллекции"
        elif clean_page == "wrapped":
            eye_lbl = "ИТОГИ И СТАТИСТИКА КОЛЛЕКЦИЙ"
            line1 = f"Тайтлов: {wr_sum.get('total_watched', 0)} · Игр: {wr_sum.get('games_total', 0)} · Стримов: {wr_sum.get('vods_count', 0)}"
            line2 = f"Средняя оценка кино: {wr_sum.get('avg_w_rating') or '—'} · Длительность VOD: {wr_sum.get('total_vod_hours', 0)} ч."
        elif clean_page in {"watchlist", "gamelist", "setup", "wishlist"}:
            eye_lbl = f"КОЛЛЕКЦИЯ {clean_page.upper()}"
            line1 = f"Элементов в базе: {cnt.get(clean_page, 0)}"
            line2 = "Оценки, отзывы, фильтры, теги и быстрый поиск · krafen.me"
        else:
            eye_lbl = "TWITCH & ПРОФИЛЬ"
            line1 = f"@{tw.get('login', TWITCH_CHANNEL)} · {tw.get('viewCount', 0)} просмотров канала" if tw else "Коллекции, музыка, статус Twitch и ссылки в одном месте"
            line2 = "Нажмите, чтобы открыть профиль, списки и live-статусы"
        ud.ellipse((114, box_y1 + 36, 124, box_y1 + 46), fill=(163, 19, 19, 255))
        ud.text((134, box_y1 + 31), eye_lbl, font=f_mono_xs, fill=(195, 195, 205, 255))
        ud.text((114, box_y1 + 68), _og_fit_text(ud, line1, f_card_title, 940), font=f_card_title, fill=(255, 255, 255, 255))
        ud.text((114, box_y1 + 112), _og_fit_text(ud, line2, f_card_sub, 940), font=f_card_sub, fill=(160, 160, 170, 255))

    canvas = _PILImage.alpha_composite(canvas, ui_layer)
    if av_img is not None:
        r_av = _og_rounded_thumb(av_img, (148, 148), 26)
        canvas.paste(r_av, (88, 138), r_av)
    if art_to_paste is not None:
        r_art = _og_rounded_thumb(art_to_paste, (132, 132), 18)
        canvas.paste(r_art, (110, box_y1 + 27), r_art)

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", compress_level=6)
    png_bytes = out.getvalue()
    etag = f'"{hashlib.sha256(png_bytes).hexdigest()[:24]}"'
    with _og_cache_lock:
        _og_image_cache[clean_page] = (now + 60.0, png_bytes, etag)
    return png_bytes


@app.api_route("/og/{page}.png", methods=["GET", "HEAD"])
def og_page_image(page: str, request: Request) -> Response:
    rate_limit(request, "og_img", 120, 60)
    png_bytes = generate_og_png(page)
    etag = f'"{hashlib.sha256(png_bytes).hexdigest()[:24]}"'
    cache_hdr = "public, max-age=60, stale-while-revalidate=300"
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache_hdr})
    headers = {
        "Cache-Control": cache_hdr,
        "ETag": etag,
        "Content-Length": str(len(png_bytes)),
        "X-Content-Type-Options": "nosniff",
    }
    if request.method == "HEAD":
        return Response(status_code=200, media_type="image/png", headers=headers)
    return Response(content=png_bytes, status_code=200, media_type="image/png", headers=headers)


@app.api_route("/api/og", methods=["GET", "HEAD"])
def api_og_image(request: Request, page: str = "index") -> Response:
    return og_page_image(page, request)


def generate_showcase_card_png(kind: str, owner: str = DEFAULT_PROFILE) -> bytes:
    """Генерирует PNG-карточку сборки ПК (/setup) или вишлиста (/wishlist) на Pillow."""
    clean_kind = kind if kind in {"setup", "wishlist"} else "setup"
    if not _PIL_AVAILABLE:
        fav = ROOT / "favicon.png"
        return fav.read_bytes() if fav.is_file() else b""
    items = read_list(clean_kind, use_cache=True, owner=owner).get("items") or []
    rows_text: list[tuple[str, str]] = []
    if clean_kind == "setup":
        for it in items[:10]:
            cat = text(it.get("category"), 28) or text(it.get("group"), 16).upper()
            nm = text(it.get("name"), 72)
            note = text(it.get("note"), 44)
            rows_text.append((cat, f"{nm}" + (f" · {note}" if note else "")))
    else:
        wanted = [i for i in items if i.get("status") != "bought"] or items
        for it in wanted[:10]:
            cat = text(it.get("category"), 24)
            price_val = float(it.get("price") or 0)
            cur = text(it.get("currency"), 8) or "RUB"
            p_str = f"{int(round(price_val))} {cur}" if price_val > 0 else "подарок"
            rows_text.append((cat, f"{text(it.get('title'), 66)} — {p_str}"))

    W = 1080
    H = max(540, 220 + max(1, len(rows_text)) * 54 + 60)
    canvas = _PILImage.new("RGBA", (W, H), (6, 6, 9, 255))
    ov = _PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    od = _PILDraw.Draw(ov)
    od.rounded_rectangle((32, 28, W - 32, H - 28), radius=24, fill=(13, 13, 18, 238), outline=(163, 19, 19, 130), width=1)
    od.line([(96, 29), (W - 96, 29)], fill=(163, 19, 19, 210), width=2)
    canvas = _PILImage.alpha_composite(canvas, ov)

    ud = _PILDraw.Draw(canvas)
    f_eyebrow = _og_font(15, bold=True, mono=True)
    f_title = _og_font(42, bold=True)
    f_tag = _og_font(15, bold=True, mono=True)
    f_row = _og_font(20, bold=False)

    heading = "PC & GEAR SETUP" if clean_kind == "setup" else "WISHLIST & PLANS"
    ud.text((68, 62), f"KRAFEN.ME // {owner.upper()}", font=f_eyebrow, fill=(163, 19, 19, 255))
    ud.text((68, 92), heading, font=f_title, fill=(245, 245, 250, 255))
    ud.line([(68, 160), (W - 68, 160)], fill=(255, 255, 255, 28), width=1)

    if not rows_text:
        ud.text((68, 210), "Список пока пуст", font=f_row, fill=(160, 160, 172, 255))
    else:
        y = 186
        for left_lbl, right_val in rows_text:
            ud.rounded_rectangle((68, y, W - 68, y + 44), radius=10, fill=(255, 255, 255, 9), outline=(255, 255, 255, 22), width=1)
            ud.text((86, y + 13), _og_fit_text(ud, left_lbl.upper(), f_tag, 175), font=f_tag, fill=(255, 122, 122, 255))
            ud.text((280, y + 10), _og_fit_text(ud, right_val, f_row, W - 368), font=f_row, fill=(236, 236, 242, 255))
            y += 54

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


@app.api_route("/api/card/{kind}.png", methods=["GET", "HEAD"])
def api_showcase_card(kind: str, request: Request) -> Response:
    rate_limit(request, "showcase_card", 60, 60)
    if kind not in {"setup", "wishlist"}:
        return j({"error": "invalid_card_kind"}, 404)
    owner = request_profile(request)
    png_bytes = generate_showcase_card_png(kind, owner=owner)
    headers = {
        "Cache-Control": "public, max-age=120, stale-while-revalidate=300",
        "Content-Length": str(len(png_bytes)),
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="krafen-{kind}.png"',
    }
    if request.method == "HEAD":
        return Response(status_code=200, media_type="image/png", headers=headers)
    return Response(content=png_bytes, status_code=200, media_type="image/png", headers=headers)


@app.get("/api/discord")
def discord_invite(request: Request, code: str = DISCORD_INVITE_CODE) -> JSONResponse:
    rate_limit(request, "discord", 60, 60)
    clean_code = re.sub(r"[^A-Za-z0-9_-]", "", text(code, 40)) or DISCORD_INVITE_CODE
    if not clean_code:
        return j({"error": "discord_code_missing"}, 503)
    cache_key = f"discord:{clean_code}"
    hit = cached_api_get(cache_key)
    if hit:
        return j(hit[1], hit[0])
    try:
        res = requests.get(
            f"{DISCORD_INVITE_BASE}/{clean_code}",
            params={"with_counts": "true"},
            headers={"Accept": "application/json", "User-Agent": "krafen-site/2.0"},
            timeout=12,
        )
        data = res.json() if res.content else {}
        if not res.ok:
            return j({"error": "discord_unavailable"}, 502)
        guild = data.get("guild") if isinstance(data.get("guild"), dict) else {}
        icon_hash = text(guild.get("icon"), 80)
        guild_id = text(guild.get("id"), 40)
        valid_icon = re.fullmatch(r"[A-Za-z0-9_]+", icon_hash) and re.fullmatch(r"\d+", guild_id)
        raw_icon_url = f"https://cdn.discordapp.com/icons/{guild_id}/{icon_hash}.png?size=128" if valid_icon else None
        icon_url = f"/api/img?u={quote(raw_icon_url, safe='')}" if raw_icon_url else None
        payload = {
            "code": clean_code,
            "name": text(guild.get("name"), 120) or "Discord Server",
            "memberCount": int(data.get("approximate_member_count") or 0),
            "onlineCount": int(data.get("approximate_presence_count") or 0),
            "icon": icon_url,
            "url": f"https://discord.gg/{clean_code}",
        }
        cached_api_set(cache_key, 180.0, 200, payload)
        return j(payload)
    except Exception:
        return j({"error": "discord_unavailable"}, 502)


# ----------------------------- Прокси обложек для РФ (/api/img) -----------------------------

_PROXY_IMG_HOSTS = _url_safety_mod.PROXY_IMG_HOSTS
_SAFE_IMG_MIMES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}
_MAX_PROXY_IMG_BYTES = 4 * 1024 * 1024
_IMG_CACHE_PRUNE_LOCK = threading.Lock()


_is_allowed_proxy_img_url = _url_safety_mod.is_allowed_proxy_img_url


def _prune_img_cache() -> None:
    if not _IMG_CACHE_PRUNE_LOCK.acquire(blocking=False):
        return
    try:
        files = [p for p in IMG_CACHE_DIR.glob("img_*.*") if p.is_file()]
        if len(files) <= 600:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for old in files[:150]:
            with contextlib.suppress(OSError):
                old.unlink()
    except OSError:
        pass
    finally:
        _IMG_CACHE_PRUNE_LOCK.release()


@app.api_route("/api/img", methods=["GET", "HEAD"])
def proxy_external_image(request: Request, u: str = "") -> Response:
    rate_limit(request, "img_proxy", 240, 60)
    target = clean_url(u)
    if not target or not _is_allowed_proxy_img_url(target):
        return j({"error": "invalid_image_url"}, 400)

    digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:32]
    etag = f'"{digest}"'
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "public, max-age=604800, immutable"},
        )

    IMG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for ext, mime in (
        (".jpg", "image/jpeg"),
        (".webp", "image/webp"),
        (".png", "image/png"),
        (".gif", "image/gif"),
        (".avif", "image/avif"),
    ):
        cached_path = IMG_CACHE_DIR / f"img_{digest}{ext}"
        if cached_path.is_file():
            headers = {
                "Cache-Control": "public, max-age=604800, immutable",
                "ETag": etag,
                "X-Content-Type-Options": "nosniff",
            }
            if request.method == "HEAD":
                return Response(status_code=200, media_type=mime, headers=headers)
            return FileResponse(cached_path, media_type=mime, headers=headers)

    cur_url = target
    try:
        for _hop in range(4):
            if not _is_allowed_proxy_img_url(cur_url):
                return j({"error": "disallowed_redirect"}, 400)
            with requests.get(
                cur_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; KrafenImgProxy/1.0)",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
                stream=True,
                timeout=(3.5, 10),
                allow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        return j({"error": "upstream_bad_redirect"}, 502)
                    if loc.startswith("/"):
                        p = urlsplit(cur_url)
                        loc = f"{p.scheme}://{p.netloc}{loc}"
                    cur_url = loc
                    continue
                if resp.status_code != 200:
                    return j({"error": "upstream_not_found"}, 404 if resp.status_code == 404 else 502)
                raw_ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                ext = _SAFE_IMG_MIMES.get(raw_ct)
                if not ext:
                    return j({"error": "unsupported_media_type"}, 502)
                buf = io.BytesIO()
                total = 0
                for chunk in resp.iter_content(chunk_size=32 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_PROXY_IMG_BYTES:
                        return j({"error": "image_too_large"}, 502)
                    buf.write(chunk)
                img_bytes = buf.getvalue()
                if not img_bytes:
                    return j({"error": "empty_image"}, 502)

                out_mime = "image/jpeg" if raw_ct == "image/jpg" else raw_ct
                final_path = IMG_CACHE_DIR / f"img_{digest}{ext}"
                tmp_path = IMG_CACHE_DIR / f".tmp_{digest}_{secrets.token_hex(4)}{ext}"
                with contextlib.suppress(OSError):
                    tmp_path.write_bytes(img_bytes)
                    os.replace(tmp_path, final_path)
                    _prune_img_cache()
                headers = {
                    "Cache-Control": "public, max-age=604800, immutable",
                    "ETag": etag,
                    "X-Content-Type-Options": "nosniff",
                    "Content-Length": str(len(img_bytes)),
                }
                if request.method == "HEAD":
                    return Response(status_code=200, media_type=out_mime, headers=headers)
                return Response(content=img_bytes, status_code=200, media_type=out_mime, headers=headers)
        return j({"error": "too_many_redirects"}, 502)
    except (requests.RequestException, OSError):
        return j({"error": "upstream_unreachable"}, 502)


# ----------------------------- VOD архив -----------------------------


def safe_name(value: str) -> bool:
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


def _vod_cache_stem(vod_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", vod_id) and ".." not in vod_id:
        return vod_id
    prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", vod_id)[:48].strip("_") or "vod"
    digest = hashlib.sha1(vod_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def _format_size_bytes(num_bytes: int | float) -> str:
    n = float(num_bytes or 0)
    if n <= 0:
        return ""
    gb = n / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    mb = n / (1024 ** 2)
    if mb >= 1.0:
        return f"{mb:.1f} MB"
    kb = max(1, round(n / 1024))
    return f"{kb} KB"


_drive_sync_lock = threading.Lock()
_drive_sync_worker_lock = threading.Lock()
_drive_sync_ts = 0.0
_FLIP_TITLE_RE = re.compile(r'<div[^>]*class="flip-entry-title"[^>]*>([\s\S]*?)</div>', re.IGNORECASE)
_FLIP_FOLDER_HREF_RE = re.compile(
    r'href="https://drive\.google\.com/(?:drive/(?:u/\d+/)?folders/|folderview\?id=)([A-Za-z0-9_-]{10,})',
    re.IGNORECASE,
)
_FLIP_FILE_HREF_RE = re.compile(
    r'href="https://(?:drive|docs)\.google\.com/(?:file/d/|open\?id=)([A-Za-z0-9_-]{10,})',
    re.IGNORECASE,
)


def parse_drive_filename(raw_name: str, fallback_key: str) -> dict[str, str]:
    clean = re.sub(r"\.(mp4|mkv|webm|mov)$", "", html.unescape(raw_name).strip(), flags=re.IGNORECASE).strip()
    date_match = re.search(r"\[(\d{4}-\d{2}-\d{2}_\d{2}-\d{2})\]", clean)
    note = ""
    title = clean
    if date_match:
        vod_id = date_match.group(1)
        prefix = clean[: date_match.start()].strip(" -—·")
        suffix = clean[date_match.end() :].strip()
        suffix = re.sub(r"^danonsha\s*-\s*", "", suffix, flags=re.IGNORECASE).strip()
        title = suffix or clean
        note = prefix
    else:
        stamp_match = re.match(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2})(?:[_-]+(.*))?$", clean)
        if stamp_match:
            sanitized = re.sub(r"\.{2,}", ".", re.sub(r"[^\w.-]+", "_", clean, flags=re.UNICODE)).strip("._ ")
            vod_id = sanitized or stamp_match.group(1)
            slug_tail = (stamp_match.group(2) or "").replace("-", " ").replace("_", " ").strip()
            title = slug_tail or "Запись стрима"
        else:
            vod_id = f"gdrive_{fallback_key}"
    return {
        "id": vod_id[:160],
        "title": title[:260] or "Запись стрима",
        "note": note[:180],
        "sort_key": vod_id[:160],
    }


def parse_drive_folder_name(raw_folder_name: str, fallback_key: str) -> dict[str, str]:
    clean = html.unescape(raw_folder_name or "").strip()
    sanitized_id = re.sub(r"\.{2,}", ".", re.sub(r"[^\w.-]+", "_", clean, flags=re.UNICODE)).strip("._ ")[:160]
    stamp_m = re.search(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2})", clean)
    if stamp_m:
        stamp = stamp_m.group(1)
        vod_id = sanitized_id if sanitized_id else stamp
        tail = clean[stamp_m.end() :].lstrip("_- —·").strip()
        fallback_title = tail.replace("-", " ").replace("_", " ").strip() or "Запись стрима"
        sort_key = vod_id if vod_id.startswith(stamp) else f"{stamp}_{vod_id}"
    else:
        vod_id = sanitized_id or f"gdrive_{fallback_key}"
        fallback_title = clean or "Запись стрима"
        sort_key = vod_id
    return {
        "id": vod_id[:160],
        "fallback_title": fallback_title[:260],
        "sort_key": sort_key[:160],
    }


def _parse_embedded_folder_html(html_text: str) -> list[dict[str, Any]]:
    """Парсит файлы и подпапки из https://drive.google.com/embeddedfolderview?id=...#list."""
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    chunks = re.split(r"""<div[^>]+class=["'](?:[^"']*\s)?flip-entry(?:\s[^"']*)?["']""", html_text, flags=re.IGNORECASE)
    for chunk in chunks[1:]:
        title_m = _FLIP_TITLE_RE.search(chunk)
        if not title_m:
            continue
        plain_name = html.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip()
        if not plain_name:
            continue
        folder_m = _FLIP_FOLDER_HREF_RE.search(chunk)
        if folder_m:
            did = folder_m.group(1)
            if did not in seen_ids:
                seen_ids.add(did)
                entries.append({"id": did, "name": plain_name, "kind": "folder", "size": 0})
            continue
        file_m = _FLIP_FILE_HREF_RE.search(chunk)
        if file_m:
            did = file_m.group(1)
            if did not in seen_ids:
                seen_ids.add(did)
                entries.append({"id": did, "name": plain_name, "kind": "file", "size": 0})
    return entries


def _list_gdrive_folder(folder_id: str) -> tuple[bool, list[dict[str, Any]]]:
    """Возвращает (ok, entries), где каждый элемент: {id, name, kind: 'file'|'folder', size: int}."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,80}", folder_id):
        return False, []

    if GDRIVE_API_KEY:
        try:
            items: list[dict[str, Any]] = []
            page_token = ""
            for _ in range(10):
                params: dict[str, Any] = {
                    "q": f"'{folder_id}' in parents and trashed = false",
                    "fields": "nextPageToken,files(id,name,mimeType,size)",
                    "pageSize": 200,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                    "key": GDRIVE_API_KEY,
                }
                if page_token:
                    params["pageToken"] = page_token
                resp = requests.get(
                    "https://www.googleapis.com/drive/v3/files",
                    params=params,
                    headers={"User-Agent": "KrafenSite/1.0"},
                    timeout=10,
                )
                if not resp.ok:
                    return False, []
                payload = resp.json()
                for f in payload.get("files") or []:
                    fid = str(f.get("id") or "").strip()
                    fname = str(f.get("name") or "").strip()
                    if not fid or not fname:
                        continue
                    mime = str(f.get("mimeType") or "")
                    kind = "folder" if mime == "application/vnd.google-apps.folder" else "file"
                    try:
                        fsize = int(f.get("size") or 0)
                    except (TypeError, ValueError):
                        fsize = 0
                    items.append({"id": fid, "name": fname, "kind": kind, "size": fsize})
                page_token = str(payload.get("nextPageToken") or "").strip()
                if not page_token:
                    return True, items
            return False, []
        except Exception:
            return False, []

    try:
        res = requests.get(
            f"https://drive.google.com/embeddedfolderview?id={folder_id}#list",
            headers={"User-Agent": "Mozilla/5.0 (compatible; KrafenSite/1.0)"},
            timeout=10,
        )
        if not res.ok:
            return False, []
        body = res.text
        if "flip-entries" not in body and "flip-entry" not in body:
            return False, []
        return True, _parse_embedded_folder_html(body)
    except Exception:
        return False, []


def _read_response_prefix(resp: requests.Response, max_bytes: int = 131072) -> str:
    """Читает префикс тела ответа через iter_content (без необработанных urllib3-исключений)."""
    buf = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) >= max_bytes:
                break
    except (requests.RequestException, OSError):
        pass
    return bytes(buf[:max_bytes]).decode("utf-8", errors="ignore")


_SAFE_GDRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")
_SAFE_GDRIVE_UUID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_STREAM_MIMES = {
    "video/mp4",
    "video/webm",
    "video/x-matroska",
    "video/quicktime",
    "video/mp2t",
    "application/octet-stream",
}


def _extract_safe_gdrive_uuid(sample: str) -> str:
    uuid_m = re.search(r'name="uuid"\s+value="([^"]+)"', sample)
    if not uuid_m:
        return ""
    cand = uuid_m.group(1).strip()
    return cand if _SAFE_GDRIVE_UUID_RE.fullmatch(cand) else ""


def _probe_gdrive_file_size(drive_id: str) -> int:
    """Определяет точный размер файла на Google Drive по 1-байтовому Range-запросу."""
    if not _SAFE_GDRIVE_ID_RE.fullmatch(drive_id):
        return 0
    base_url = "https://drive.usercontent.google.com/download"
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
        "Range": "bytes=0-0",
    }
    params: dict[str, str] = {"id": drive_id, "export": "download", "confirm": "t"}
    session = requests.Session()
    try:
        resp = session.get(base_url, params=params, headers=headers, stream=True, timeout=(3, 8))
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/html" in ctype:
            sample = _read_response_prefix(resp)
            resp.close()
            found_uuid = _extract_safe_gdrive_uuid(sample)
            if not found_uuid:
                return 0
            params["uuid"] = found_uuid
            resp = session.get(base_url, params=params, headers=headers, stream=True, timeout=(3, 8))
        cr = resp.headers.get("Content-Range") or ""
        cl = resp.headers.get("Content-Length") or ""
        resp.close()
        m = re.search(r"/(\d+)\s*$", cr)
        if m:
            return int(m.group(1))
        if resp.status_code == 200 and cl.isdigit():
            return int(cl)
    except Exception:
        return 0
    finally:
        session.close()
    return 0


def _download_gdrive_small_bytes(drive_id: str, max_bytes: int = 8 * 1024 * 1024) -> bytes | None:
    """Скачивает небольшой публичный файл с Google Drive (meta.json, chat.jsonl, thumb.jpg)."""
    if not _SAFE_GDRIVE_ID_RE.fullmatch(drive_id):
        return None
    base_url = "https://drive.usercontent.google.com/download"
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    }
    params: dict[str, str] = {"id": drive_id, "export": "download", "confirm": "t"}
    session = requests.Session()
    try:
        resp = session.get(base_url, params=params, headers=headers, stream=True, timeout=(4, 15))
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/html" in ctype:
            sample = _read_response_prefix(resp)
            resp.close()
            found_uuid = _extract_safe_gdrive_uuid(sample)
            if not found_uuid:
                return None
            params["uuid"] = found_uuid
            resp = session.get(base_url, params=params, headers=headers, stream=True, timeout=(4, 15))
            ctype = (resp.headers.get("content-type") or "").lower()

        if resp.status_code >= 400 or "text/html" in ctype:
            resp.close()
            return None

        buf = io.BytesIO()
        total = 0
        for chunk in resp.iter_content(chunk_size=32 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                resp.close()
                return None
            buf.write(chunk)
        resp.close()
        return buf.getvalue()
    except (requests.RequestException, OSError):
        return None
    finally:
        session.close()


def _upsert_drive_vod(conn: sqlite3.Connection, row_data: dict[str, Any]) -> None:
    # Удаляем конфликтующие дубли с тем же drive_id под другим id, если такие были
    conn.execute(
        "DELETE FROM drive_vods WHERE drive_id = ? AND id != ?",
        (row_data["drive_id"], row_data["id"]),
    )
    conn.execute(
        """
        INSERT INTO drive_vods (
            id, drive_id, title, size_label, note, sort_key,
            folder_drive_id, chat_drive_id, thumb_drive_id, meta_drive_id, transcript_drive_id,
            game, duration_s, started_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            drive_id = excluded.drive_id,
            title = excluded.title,
            size_label = CASE WHEN excluded.size_label != '' THEN excluded.size_label ELSE drive_vods.size_label END,
            note = CASE WHEN drive_vods.note != '' AND excluded.note = '' THEN drive_vods.note ELSE excluded.note END,
            sort_key = excluded.sort_key,
            folder_drive_id = excluded.folder_drive_id,
            chat_drive_id = excluded.chat_drive_id,
            thumb_drive_id = excluded.thumb_drive_id,
            meta_drive_id = excluded.meta_drive_id,
            transcript_drive_id = excluded.transcript_drive_id,
            game = excluded.game,
            duration_s = CASE WHEN excluded.duration_s > 0 THEN excluded.duration_s ELSE drive_vods.duration_s END,
            started_at = CASE WHEN excluded.started_at != '' THEN excluded.started_at ELSE drive_vods.started_at END
        """,
        (
            row_data["id"],
            row_data["drive_id"],
            row_data["title"],
            row_data.get("size_label", ""),
            row_data.get("note", ""),
            row_data["sort_key"],
            row_data.get("folder_drive_id", ""),
            row_data.get("chat_drive_id", ""),
            row_data.get("thumb_drive_id", ""),
            row_data.get("meta_drive_id", ""),
            row_data.get("transcript_drive_id", ""),
            row_data.get("game", ""),
            int(row_data.get("duration_s") or 0),
            row_data.get("started_at", ""),
        ),
    )


def _inspect_drive_vod_subfolder(
    folder_drive_id: str,
    folder_name: str,
    existing: dict[str, Any] | None,
    force: bool = False,
) -> dict[str, Any] | None:
    """
    Читает структуру подпапки записи на Google Drive формата:
      <vod_folder>/
        ├── video.mp4
        ├── chat.jsonl
        ├── meta.json
        └── thumb.jpg
    """
    parsed_folder = parse_drive_folder_name(folder_name, folder_drive_id[:12])
    if (
        not force
        and existing
        and existing.get("drive_id")
        and existing.get("size_label")
        and (existing.get("meta_drive_id") or existing.get("thumb_drive_id"))
    ):
        return None

    ok, sub_entries = _list_gdrive_folder(folder_drive_id)
    if not ok or not sub_entries:
        return None

    files_by_lower: dict[str, dict[str, Any]] = {}
    all_files: list[dict[str, Any]] = []
    for item in sub_entries:
        if item["kind"] != "file":
            continue
        all_files.append(item)
        files_by_lower[item["name"].lower()] = item

    meta_entry = files_by_lower.get("meta.json")
    meta_obj: dict[str, Any] = {}
    if meta_entry:
        raw_meta = _download_gdrive_small_bytes(meta_entry["id"], max_bytes=256 * 1024)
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

    video_entry = files_by_lower.get(preferred_video) or files_by_lower.get("video.mp4")
    if not video_entry:
        for f in all_files:
            low = f["name"].lower()
            if low.endswith((".mp4", ".mkv", ".webm", ".mov")) and not re.search(r"\.part\d+\.mp4$", low):
                video_entry = f
                break
    if not video_entry:
        return None

    chat_entry = files_by_lower.get(preferred_chat) or files_by_lower.get("chat.jsonl")
    if not chat_entry:
        for f in all_files:
            if f["name"].lower().endswith(".jsonl"):
                chat_entry = f
                break

    thumb_entry = files_by_lower.get(preferred_thumb) or files_by_lower.get("thumb.jpg")
    if not thumb_entry:
        for f in all_files:
            low = f["name"].lower()
            if low.startswith("thumb.") and low.endswith((".jpg", ".jpeg", ".png", ".webp")):
                thumb_entry = f
                break
        if not thumb_entry:
            for f in all_files:
                if f["name"].lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    thumb_entry = f
                    break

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
            size_bytes = _probe_gdrive_file_size(video_entry["id"])
        size_label = _format_size_bytes(size_bytes)

    transcript_entry = (
        files_by_lower.get(preferred_transcript)
        or files_by_lower.get("transcript.vtt")
        or files_by_lower.get("subtitles.vtt")
    )
    if not transcript_entry:
        for f in all_files:
            if f["name"].lower().endswith(".vtt"):
                transcript_entry = f
                break

    return {
        "id": parsed_folder["id"],
        "drive_id": video_entry["id"],
        "title": title,
        "size_label": size_label,
        "note": note,
        "sort_key": parsed_folder["sort_key"],
        "folder_drive_id": folder_drive_id,
        "chat_drive_id": chat_entry["id"] if chat_entry else "",
        "thumb_drive_id": thumb_entry["id"] if thumb_entry else "",
        "meta_drive_id": meta_entry["id"] if meta_entry else "",
        "transcript_drive_id": transcript_entry["id"] if transcript_entry else "",
        "game": game,
        "duration_s": duration_s,
        "started_at": started_at,
    }


def _sync_drive_vods_worker(folder_id: str, force: bool = False) -> None:
    global _drive_sync_failures
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,80}", folder_id):
        return
    if not _drive_sync_worker_lock.acquire(blocking=False):
        return
    try:
        ok, top_entries = _list_gdrive_folder(folder_id)
        if not ok:
            _drive_sync_failures += 1
            if _drive_sync_failures >= 3:
                _maybe_send_admin_tg_alert(
                    "gdrive_sync",
                    f"[krafen.me] Google Drive VOD sync не отвечает ({_drive_sync_failures} попытки подряд)",
                    cooldown_s=7200.0,
                )
            return
        _drive_sync_failures = 0

        with _db_lock, db_connect() as conn:
            existing_rows = {
                str(r["folder_drive_id"]): dict(r)
                for r in conn.execute("SELECT * FROM drive_vods WHERE folder_drive_id != ''").fetchall()
            }

        prepared_rows: list[dict[str, Any]] = []
        seen_folder_ids: set[str] = set()
        seen_flat_drive_ids: set[str] = set()

        for entry in top_entries:
            if entry["kind"] == "folder":
                f_id = entry["id"]
                seen_folder_ids.add(f_id)
                sub_row = _inspect_drive_vod_subfolder(
                    f_id,
                    entry["name"],
                    existing_rows.get(f_id),
                    force=force,
                )
                if sub_row:
                    prepared_rows.append(sub_row)
            elif entry["kind"] == "file":
                plain_title = entry["name"]
                if not plain_title.lower().endswith((".mp4", ".mkv", ".webm", ".mov")):
                    continue
                seen_flat_drive_ids.add(entry["id"])
                parsed = parse_drive_filename(plain_title, entry["id"][:12])
                prepared_rows.append(
                    {
                        "id": parsed["id"],
                        "drive_id": entry["id"],
                        "title": parsed["title"],
                        "size_label": _format_size_bytes(entry.get("size") or 0),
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
                )

        if not top_entries and not GDRIVE_API_KEY:
            return

        with _db_lock, db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for row_data in prepared_rows:
                    _upsert_drive_vod(conn, row_data)
                if top_entries:
                    # Удаляем записи подпапок, которые были удалены из Google Drive
                    for old_folder_id, old_row in existing_rows.items():
                        if old_folder_id not in seen_folder_ids:
                            conn.execute("DELETE FROM drive_vods WHERE id = ?", (old_row["id"],))
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
    except Exception:
        pass
    finally:
        _drive_sync_worker_lock.release()


_drive_poller_started = False


def _start_drive_vods_poller() -> None:
    global _drive_poller_started
    if _drive_poller_started or not GDRIVE_FOLDER_ID:
        return
    _drive_poller_started = True

    def _poller() -> None:
        maybe_sync_drive_vods(force=False)
        while True:
            time.sleep(90)
            maybe_sync_drive_vods(force=False)

    threading.Thread(target=_poller, name="gdrive-vods-poller", daemon=True).start()


def maybe_sync_drive_vods(force: bool = False) -> None:
    global _drive_sync_ts
    if not GDRIVE_FOLDER_ID:
        return
    now = time.time()
    min_interval = 12.0 if force else 60.0
    with _drive_sync_lock:
        if now - _drive_sync_ts < min_interval:
            return
        _drive_sync_ts = now
    if force:
        _sync_drive_vods_worker(GDRIVE_FOLDER_ID, force=True)
    else:
        threading.Thread(target=_sync_drive_vods_worker, args=(GDRIVE_FOLDER_ID, False), daemon=True).start()


def _parse_vod_chapters(raw_chapters: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_chapters, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw_chapters[:40]:
        if isinstance(entry, dict):
            sec = max(0, _safe_int(entry.get("t") if "t" in entry else entry.get("time"), 0))
            title = text(entry.get("title") or entry.get("label") or entry.get("name"), 120)
            if title:
                out.append({"t": sec, "title": title})
    return sorted(out, key=lambda x: x["t"])


def list_vods(force_sync: bool = False, *, include_hidden: bool = False) -> list[dict[str, Any]]:
    if force_sync:
        maybe_sync_drive_vods(force=True)

    vods_by_id: dict[str, dict[str, Any]] = {}

    if RECORD_DIR.exists():
        for folder in sorted(RECORD_DIR.iterdir(), reverse=True):
            if not folder.is_dir() or not safe_name(folder.name):
                continue
            meta_file = folder / "meta.json"
            if not meta_file.is_file():
                continue
            try:
                raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw_meta, dict):
                continue
            raw_vfile = text(raw_meta.get("video_file"), 120) or "video.mp4"
            video_file = raw_vfile if safe_name(raw_vfile) else "video.mp4"
            raw_tfile = text(raw_meta.get("thumb_file"), 120) or "thumb.jpg"
            thumb_file = raw_tfile if safe_name(raw_tfile) else "thumb.jpg"
            q_id = quote(folder.name, safe="")
            vods_by_id[folder.name] = {
                "id": folder.name,
                "source": "local",
                "title": text(raw_meta.get("title"), 260) or folder.name,
                "game": text(raw_meta.get("game"), 120),
                "duration_s": max(0, _safe_int(raw_meta.get("duration_s"), 0)),
                "started_at": text(raw_meta.get("started_at") or raw_meta.get("record_started_at"), 64),
                "size_label": text(raw_meta.get("size_label"), 40),
                "note": text(raw_meta.get("note"), 180),
                "video_file": video_file,
                "has_chat": (folder / "chat.jsonl").is_file(),
                "has_transcript": any((folder / fn).is_file() for fn in ("transcript.vtt", "subtitles.vtt")),
                "has_video": (folder / video_file).is_file() or (folder / "video.mp4").is_file(),
                "has_thumb": (folder / thumb_file).is_file() or (folder / "thumb.jpg").is_file(),
                "thumb_url": f"/api/vods/{q_id}/thumb",
                "thumb_fallbacks": [],
                "chapters": _parse_vod_chapters(raw_meta.get("chapters")),
                "sort_key": folder.name,
            }

    with _db_lock, db_connect() as conn:
        rows = conn.execute("SELECT * FROM drive_vods ORDER BY sort_key DESC").fetchall()
        for r in rows:
            vid = r["id"]
            if vid in vods_by_id:
                continue
            q_vid = quote(vid, safe="")
            drive_id = r["drive_id"]
            thumb_drive_id = r["thumb_drive_id"] or ""
            chat_drive_id = r["chat_drive_id"] or ""
            folder_drive_id = r["folder_drive_id"] or ""

            raw_fallbacks: list[str] = []
            if thumb_drive_id:
                raw_fallbacks.append(f"https://drive.google.com/thumbnail?id={thumb_drive_id}&sz=w960")
                raw_fallbacks.append(f"https://lh3.googleusercontent.com/d/{thumb_drive_id}=w960")
            raw_fallbacks.append(f"https://drive.google.com/thumbnail?id={drive_id}&sz=w960")
            raw_fallbacks.append(f"https://lh3.googleusercontent.com/d/{drive_id}=w960")
            fallbacks = [f"/api/img?u={quote(u, safe='')}" for u in raw_fallbacks]

            vods_by_id[vid] = {
                "id": vid,
                "source": "gdrive",
                "drive_id": drive_id,
                "folder_drive_id": folder_drive_id,
                "title": r["title"],
                "game": r["game"] or "",
                "duration_s": int(r["duration_s"] or 0),
                "started_at": r["started_at"] or "",
                "size_label": r["size_label"] or "",
                "note": r["note"] or "",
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
                "has_transcript": bool((r["transcript_drive_id"] or "").strip()) if "transcript_drive_id" in r.keys() else False,
                "has_video": True,
                "sort_key": r["sort_key"],
            }

    overrides = read_vod_overrides()
    final_vods: list[dict[str, Any]] = []
    for vid, entry in vods_by_id.items():
        ov = overrides.get(vid) if isinstance(overrides.get(vid), dict) else None
        is_hidden = bool(ov and ov.get("hidden"))
        if is_hidden and not include_hidden:
            continue
        orig_title = str(entry.get("title") or "")
        orig_note = str(entry.get("note") or "")
        custom_title = text(ov.get("custom_title"), 260) if ov else ""
        custom_note = text(ov.get("custom_note"), 180) if ov else ""
        if custom_title:
            entry["title"] = custom_title
        if custom_note:
            entry["note"] = custom_note
        if include_hidden:
            entry["orig_title"] = orig_title
            entry["orig_note"] = orig_note
            entry["custom_title"] = custom_title
            entry["custom_note"] = custom_note
            entry["hidden"] = is_hidden
        final_vods.append(entry)

    if not force_sync:
        maybe_sync_drive_vods(force=False)
    return sorted(final_vods, key=lambda x: str(x.get("sort_key") or x.get("id") or ""), reverse=True)


def find_vod(vod_id: str) -> Path | None:
    if not safe_name(vod_id):
        return None
    folder = RECORD_DIR / vod_id
    return folder if folder.is_dir() else None


def _get_drive_vod_row(vod_id: str) -> dict[str, Any] | None:
    if not safe_name(vod_id):
        return None
    with _db_lock, db_connect() as conn:
        row = conn.execute("SELECT * FROM drive_vods WHERE id = ?", (vod_id,)).fetchone()
        return dict(row) if row else None


@app.get("/api/vods")
def api_vods(request: Request, refresh: str = "") -> JSONResponse:
    force = refresh in {"1", "true", "yes"}
    if force:
        rate_limit(request, "vods_refresh", 6, 60)
    folder_url = f"https://drive.google.com/drive/folders/{GDRIVE_FOLDER_ID}" if GDRIVE_FOLDER_ID else ""
    return j(
        {"vods": list_vods(force_sync=force), "folder_url": folder_url},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/vods/{vod_id}/chat")
def vod_chat(vod_id: str, request: Request):
    rate_limit(request, "vod_chat", 60, 60)
    if not safe_name(vod_id):
        return j({"error": "not found"}, 404)
    chat_headers = {"X-Content-Type-Options": "nosniff"}
    folder = find_vod(vod_id)
    chat = folder / "chat.jsonl" if folder else None
    if chat and chat.is_file():
        return FileResponse(chat, media_type=MIME[".jsonl"], headers=chat_headers)

    row = _get_drive_vod_row(vod_id)
    chat_drive_id = str(row.get("chat_drive_id") or "").strip() if row else ""
    if not chat_drive_id:
        return j({"error": "no chat"}, 404)

    cached_chat = CHAT_CACHE_DIR / f"{_vod_cache_stem(vod_id)}.jsonl"
    pub_chat_headers = {"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"}
    if cached_chat.is_file() and cached_chat.stat().st_size > 0:
        return FileResponse(cached_chat, media_type=MIME[".jsonl"], headers=pub_chat_headers)

    raw_chat = _download_gdrive_small_bytes(chat_drive_id, max_bytes=20 * 1024 * 1024)
    if not raw_chat:
        return j({"error": "chat_unavailable"}, 502)

    CHAT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_chat = cached_chat.with_name(f".{cached_chat.stem}.{secrets.token_hex(4)}.jsonl")
    try:
        tmp_chat.write_bytes(raw_chat)
        tmp_chat.replace(cached_chat)
    except OSError:
        return Response(content=raw_chat, media_type=MIME[".jsonl"], headers=chat_headers)
    finally:
        if tmp_chat.exists():
            tmp_chat.unlink(missing_ok=True)

    return FileResponse(cached_chat, media_type=MIME[".jsonl"], headers=pub_chat_headers)


def _parse_vtt_seconds(raw_ts: str) -> float:
    parts = raw_ts.strip().replace(",", ".").split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return 0.0


def _parse_webvtt_cues(vtt_text: str) -> list[dict[str, Any]]:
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
                "start": round(_parse_vtt_seconds(start_s), 2),
                "end": round(_parse_vtt_seconds(end_s), 2),
                "text": cue_txt[:300],
            }
        )
    return cues[:6000]


@app.get("/api/vods/{vod_id}/transcript")
def vod_transcript(vod_id: str, request: Request, format: str = "json") -> Response:
    rate_limit(request, "vod_transcript", 60, 60)
    if not safe_name(vod_id):
        return j({"error": "not found"}, 404)
    raw_vtt: bytes | None = None
    folder = find_vod(vod_id)
    if folder:
        for fn in ("transcript.vtt", "subtitles.vtt"):
            cand = folder / fn
            if cand.is_file():
                raw_vtt = cand.read_bytes()
                break
    if raw_vtt is None:
        row = _get_drive_vod_row(vod_id)
        tr_drive_id = str(row.get("transcript_drive_id") or "").strip() if row else ""
        if not tr_drive_id:
            return j({"cues": []})
        cached_vtt = CHAT_CACHE_DIR / f"sub_{_vod_cache_stem(vod_id)}.vtt"
        if cached_vtt.is_file() and cached_vtt.stat().st_size > 0:
            raw_vtt = cached_vtt.read_bytes()
        else:
            raw_vtt = _download_gdrive_small_bytes(tr_drive_id, max_bytes=10 * 1024 * 1024)
            if raw_vtt:
                CHAT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    cached_vtt.write_bytes(raw_vtt)
    if not raw_vtt:
        return j({"cues": []})
    vtt_str = raw_vtt.decode("utf-8", errors="replace")
    if format == "vtt":
        return Response(content=vtt_str.encode("utf-8"), media_type="text/vtt; charset=utf-8")
    return j({"cues": _parse_webvtt_cues(vtt_str)})


def video_file_for(folder: Path, filename: str) -> Path | None:
    if not safe_name(filename):
        return None
    direct = folder / filename
    if direct.is_file():
        return direct
    fallback = folder / "video.mp4"
    return fallback if fallback.is_file() else None


@app.api_route("/vods/{vod_id}/{filename}", methods=["GET", "HEAD"])
def vod_video(vod_id: str, filename: str, request: Request) -> Response:
    folder = find_vod(vod_id)
    if not folder:
        return j({"error": "not found"}, 404)
    video = video_file_for(folder, filename or "video.mp4")
    if not video:
        return j({"error": "not found"}, 404)
    size = video.stat().st_size
    media_type = MIME.get(video.suffix.lower(), "video/mp4")
    start, end = 0, max(0, size - 1)
    range_header = (request.headers.get("range") or "").strip()
    status_code = 200
    if range_header and range_header.lower().startswith("bytes="):
        if size <= 0:
            return j({"error": "range not satisfiable"}, 416, {"Content-Range": "bytes */0"})
        raw_range = range_header[6:].strip()
        if "," in raw_range or "-" not in raw_range:
            return j({"error": "bad range"}, 416, {"Content-Range": f"bytes */{size}"})
        start_s, _, end_s = raw_range.partition("-")
        start_s, end_s = start_s.strip(), end_s.strip()
        if not start_s and not end_s:
            return j({"error": "bad range"}, 416, {"Content-Range": f"bytes */{size}"})
        try:
            if not start_s:
                suffix_len = int(end_s)
                if suffix_len <= 0:
                    return j({"error": "range not satisfiable"}, 416, {"Content-Range": f"bytes */{size}"})
                start = max(0, size - suffix_len)
                end = size - 1
            else:
                start = int(start_s)
                end = int(end_s) if end_s else size - 1
                if start < 0 or start >= size or end < start:
                    return j({"error": "range not satisfiable"}, 416, {"Content-Range": f"bytes */{size}"})
                end = min(end, size - 1)
        except ValueError:
            return j({"error": "bad range"}, 416, {"Content-Range": f"bytes */{size}"})
        status_code = 206
    length = (end - start + 1) if size > 0 else 0

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length)}
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=media_type, headers=headers)

    def iterator():
        with video.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(iterator(), status_code=status_code, media_type=media_type, headers=headers)


_gdrive_uuid_cache: dict[str, tuple[float, str]] = {}
_gdrive_uuid_lock = threading.Lock()
_gdrive_unreachable_until: float = 0.0
_thumb_locks_guard = threading.Lock()
_thumb_locks: dict[str, threading.Lock] = {}
_thumb_sem = threading.BoundedSemaphore(2)


def _get_thumb_lock(vod_id: str) -> threading.Lock:
    with _thumb_locks_guard:
        if len(_thumb_locks) > 512:
            for k in list(_thumb_locks.keys())[:256]:
                if not _thumb_locks[k].locked():
                    _thumb_locks.pop(k, None)
        lk = _thumb_locks.get(vod_id)
        if lk is None:
            lk = threading.Lock()
            _thumb_locks[vod_id] = lk
        return lk


def _atomic_write_bytes(dest: Path, payload: bytes) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{secrets.token_hex(4)}.jpg")
    try:
        tmp.write_bytes(payload)
        tmp.replace(dest)
        return True
    except OSError:
        return dest.is_file() and dest.stat().st_size > 1024
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _find_ffmpeg_bin() -> str | None:
    for candidate in (ROOT / "ffmpeg.exe", ROOT / "ffmpeg", ROOT / "recorder" / "ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate.resolve())
    return shutil.which("ffmpeg")


def _extract_ffmpeg_frame(input_target: str, dest: Path, seek_seconds: list[int]) -> bool:
    ffmpeg_exe = _find_ffmpeg_bin()
    if not ffmpeg_exe:
        return False
    is_remote = input_target.startswith("https://")
    proto_whitelist = "http,https,tcp,tls,crypto" if is_remote else "file,crypto,data"
    safe_target = input_target if is_remote else str(Path(input_target).resolve())
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{secrets.token_hex(4)}.jpg")
    for ss in seek_seconds:
        try:
            subprocess.run(
                [
                    ffmpeg_exe, "-nostdin", "-y",
                    "-protocol_whitelist", proto_whitelist,
                    "-ss", str(int(ss)),
                    "-i", safe_target,
                    "-frames:v", "1",
                    "-vf", "scale=960:-2",
                    "-q:v", "3",
                    str(tmp),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_WIN_NO_WINDOW,
                timeout=22,
                check=False,
            )
            if tmp.is_file() and tmp.stat().st_size > 1024:
                try:
                    tmp.replace(dest)
                except OSError:
                    pass
                return dest.is_file() and dest.stat().st_size > 1024
        except Exception:
            pass
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return False


def _cache_gdrive_uuid(drive_id: str, found_uuid: str) -> None:
    now = time.time()
    with _gdrive_uuid_lock:
        if len(_gdrive_uuid_cache) > 512:
            expired = [k for k, v in _gdrive_uuid_cache.items() if v[0] <= now]
            for k in expired:
                _gdrive_uuid_cache.pop(k, None)
            if len(_gdrive_uuid_cache) > 512:
                _gdrive_uuid_cache.pop(next(iter(_gdrive_uuid_cache)))
        _gdrive_uuid_cache[drive_id] = (now + 1200, found_uuid)


def _resolve_gdrive_direct_url(drive_id: str) -> str | None:
    global _gdrive_unreachable_until
    if not _SAFE_GDRIVE_ID_RE.fullmatch(drive_id):
        return None
    now = time.time()
    if now < _gdrive_unreachable_until:
        return None
    with _gdrive_uuid_lock:
        entry = _gdrive_uuid_cache.get(drive_id)
        if entry and entry[0] > now and _SAFE_GDRIVE_UUID_RE.fullmatch(entry[1]):
            return f"https://drive.usercontent.google.com/download?id={drive_id}&export=download&confirm=t&uuid={entry[1]}"

    base_url = "https://drive.usercontent.google.com/download"
    params = {"id": drive_id, "export": "download", "confirm": "t"}
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Range": "bytes=0-1023",
    }
    try:
        with requests.get(base_url, params=params, headers=headers, stream=True, timeout=(3, 10)) as r:
            ctype = (r.headers.get("content-type") or "").lower()
            if "text/html" in ctype:
                sample = _read_response_prefix(r)
                found_uuid = _extract_safe_gdrive_uuid(sample)
                if found_uuid:
                    _cache_gdrive_uuid(drive_id, found_uuid)
                    return f"{base_url}?id={drive_id}&export=download&confirm=t&uuid={found_uuid}"
                return None
            if r.status_code in (200, 206):
                return f"{base_url}?id={drive_id}&export=download&confirm=t"
    except (requests.RequestException, OSError):
        _gdrive_unreachable_until = time.time() + 25
    return None


@app.get("/api/vods/{vod_id}/thumb")
def vod_thumb(vod_id: str) -> Response:
    global _gdrive_unreachable_until
    if not safe_name(vod_id):
        return j({"error": "not found"}, 404)

    cache_headers = {"Cache-Control": "public, max-age=86400"}
    folder = find_vod(vod_id)
    if folder:
        thumb_path = folder / "thumb.jpg"
        if thumb_path.is_file() and thumb_path.stat().st_size > 512:
            return FileResponse(thumb_path, media_type="image/jpeg", headers=cache_headers)
        meta_file = folder / "meta.json"
        video_name = "video.mp4"
        duration_s = 0
        if meta_file.is_file():
            try:
                m = json.loads(meta_file.read_text(encoding="utf-8"))
                video_name = text(m.get("video_file"), 120) or "video.mp4"
                duration_s = int(m.get("duration_s") or 0)
            except Exception:
                pass
        video = video_file_for(folder, video_name)
        if video:
            with _get_thumb_lock(vod_id):
                if not (thumb_path.is_file() and thumb_path.stat().st_size > 512):
                    with _thumb_sem:
                        seeks = [min(180, max(5, duration_s // 5)) if duration_s > 10 else 5, 1]
                        _extract_ffmpeg_frame(str(video), thumb_path, seeks)
            if thumb_path.is_file() and thumb_path.stat().st_size > 512:
                return FileResponse(thumb_path, media_type="image/jpeg", headers=cache_headers)
        return j({"error": "no thumb"}, 404)

    row = _get_drive_vod_row(vod_id)
    drive_id = str(row.get("drive_id") or "").strip() if row else ""
    thumb_drive_id = str(row.get("thumb_drive_id") or "").strip() if row else ""
    if not drive_id:
        return j({"error": "not found"}, 404)

    cached_path = THUMB_CACHE_DIR / f"{_vod_cache_stem(vod_id)}.jpg"
    if cached_path.is_file() and cached_path.stat().st_size > 512:
        return FileResponse(cached_path, media_type="image/jpeg", headers=cache_headers)

    if time.time() < _gdrive_unreachable_until:
        return j({"error": "thumb_unavailable"}, 404)

    with _get_thumb_lock(vod_id):
        if cached_path.is_file() and cached_path.stat().st_size > 512:
            return FileResponse(cached_path, media_type="image/jpeg", headers=cache_headers)
        if time.time() < _gdrive_unreachable_until:
            return j({"error": "thumb_unavailable"}, 404)

        with _thumb_sem:
            # 1) Если в подпапке записи на Google Drive лежит готовый thumb.jpg — забираем его напрямую
            if thumb_drive_id:
                raw_thumb = _download_gdrive_small_bytes(thumb_drive_id, max_bytes=4 * 1024 * 1024)
                if raw_thumb and len(raw_thumb) > 512:
                    if _atomic_write_bytes(cached_path, raw_thumb):
                        return FileResponse(cached_path, media_type="image/jpeg", headers=cache_headers)

            # 2) Локальный ffmpeg по прямому потоку видео
            if _find_ffmpeg_bin():
                direct_url = _resolve_gdrive_direct_url(drive_id)
                if direct_url and _extract_ffmpeg_frame(direct_url, cached_path, [180, 30, 3]):
                    return FileResponse(cached_path, media_type="image/jpeg", headers=cache_headers)

            # 3) Превью от Google Drive (для thumb.jpg или для video.mp4)
            if time.time() >= _gdrive_unreachable_until:
                ua = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
                candidate_urls: list[str] = []
                if thumb_drive_id:
                    candidate_urls.append(f"https://drive.google.com/thumbnail?id={thumb_drive_id}&sz=w960")
                    candidate_urls.append(f"https://lh3.googleusercontent.com/d/{thumb_drive_id}=w960")
                candidate_urls.append(f"https://drive.google.com/thumbnail?id={drive_id}&sz=w960")
                candidate_urls.append(f"https://lh3.googleusercontent.com/d/{drive_id}=w960")
                for candidate_url in candidate_urls:
                    try:
                        r = requests.get(candidate_url, headers=ua, timeout=(3, 10))
                        ctype = (r.headers.get("content-type") or "").lower()
                        if r.status_code == 200 and ctype.startswith("image/") and len(r.content) > 512:
                            if _atomic_write_bytes(cached_path, r.content):
                                return FileResponse(cached_path, media_type="image/jpeg", headers=cache_headers)
                    except (requests.RequestException, OSError):
                        continue

    return j({"error": "thumb_unavailable"}, 404)


@app.post("/api/vods/{vod_id}/thumb")
async def cache_client_vod_thumb(vod_id: str, request: Request) -> JSONResponse:
    if not safe_name(vod_id):
        return j({"error": "not found"}, 404)
    require_same_origin(request)
    require_admin(request, DEFAULT_PROFILE)
    rate_limit(request, "vod_thumb_cache", 24, 60)

    folder = find_vod(vod_id)
    if folder:
        dest = folder / "thumb.jpg"
    elif _resolve_drive_id(vod_id):
        dest = THUMB_CACHE_DIR / f"{_vod_cache_stem(vod_id)}.jpg"
    else:
        return j({"error": "not found"}, 404)

    if dest.is_file() and dest.stat().st_size > 1024:
        return j({"cached": True, "already": True})

    raw = await request.body()
    if len(raw) < 1024 or len(raw) > 524288:
        return j({"error": "invalid_size"}, 400)
    if raw[:3] != b"\xff\xd8\xff" or raw[-2:] != b"\xff\xd9":
        return j({"error": "invalid_jpeg"}, 400)

    def _save_thumb_sync() -> None:
        with _get_thumb_lock(vod_id):
            if not (dest.is_file() and dest.stat().st_size > 1024):
                _atomic_write_bytes(dest, raw)

    await asyncio.to_thread(_save_thumb_sync)
    return j({"cached": True})


def _resolve_drive_id(vod_id: str) -> str | None:
    if not safe_name(vod_id):
        return None
    with _db_lock, db_connect() as conn:
        row = conn.execute("SELECT drive_id FROM drive_vods WHERE id = ?", (vod_id,)).fetchone()
        return str(row["drive_id"]) if row and row["drive_id"] else None


@app.api_route("/api/vods/{vod_id}/stream", methods=["GET", "HEAD"])
def vod_stream(vod_id: str, request: Request) -> Response:
    folder = find_vod(vod_id)
    if folder:
        meta_path = folder / "meta.json"
        video_name = "video.mp4"
        if meta_path.is_file():
            try:
                meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                video_name = str(meta_obj.get("video_file") or "video.mp4")
            except Exception:
                pass
        return vod_video(vod_id, video_name, request)

    drive_id = _resolve_drive_id(vod_id)
    if not drive_id or not _SAFE_GDRIVE_ID_RE.fullmatch(drive_id):
        return j({"error": "not found"}, 404)

    now = time.time()
    cached_uuid = ""
    with _gdrive_uuid_lock:
        entry = _gdrive_uuid_cache.get(drive_id)
        if entry and entry[0] > now and _SAFE_GDRIVE_UUID_RE.fullmatch(entry[1]):
            cached_uuid = entry[1]

    req_headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    }
    range_header = (request.headers.get("range") or "").strip()
    if range_header:
        if not re.fullmatch(r"bytes=\d{0,16}-\d{0,16}", range_header, flags=re.IGNORECASE):
            return j({"error": "bad range"}, 416)
        req_headers["Range"] = range_header

    base_url = "https://drive.usercontent.google.com/download"
    params: dict[str, str] = {"id": drive_id, "export": "download", "confirm": "t"}
    if cached_uuid:
        params["uuid"] = cached_uuid

    session = requests.Session()
    try:
        upstream = session.request(
            "GET" if request.method == "HEAD" and not cached_uuid else request.method,
            base_url,
            params=params,
            headers=req_headers,
            stream=True,
            timeout=(4, 30),
        )
        ctype = (upstream.headers.get("content-type") or "").lower()
        if "text/html" in ctype:
            if cached_uuid:
                with _gdrive_uuid_lock:
                    _gdrive_uuid_cache.pop(drive_id, None)
            html_sample = _read_response_prefix(upstream)
            upstream.close()
            found_uuid = _extract_safe_gdrive_uuid(html_sample)
            if not found_uuid and request.method == "HEAD" and cached_uuid:
                probe_params = {"id": drive_id, "export": "download", "confirm": "t"}
                probe_headers = dict(req_headers)
                probe_headers.setdefault("Range", "bytes=0-1023")
                with session.get(base_url, params=probe_params, headers=probe_headers, stream=True, timeout=(4, 15)) as probe:
                    if "text/html" in (probe.headers.get("content-type") or "").lower():
                        found_uuid = _extract_safe_gdrive_uuid(_read_response_prefix(probe))
            if found_uuid:
                _cache_gdrive_uuid(drive_id, found_uuid)
                params["uuid"] = found_uuid
                upstream = session.request(
                    request.method,
                    base_url,
                    params=params,
                    headers=req_headers,
                    stream=True,
                    timeout=(4, 30),
                )
                ctype = (upstream.headers.get("content-type") or "").lower()

        if upstream.status_code >= 400 or "text/html" in ctype:
            upstream.close()
            session.close()
            return j({"error": "upstream_unavailable"}, 502)
    except (requests.RequestException, OSError):
        session.close()
        return j({"error": "upstream_unreachable"}, 502)

    want_download = (request.query_params.get("download") or "").strip() == "1"
    dl_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", vod_id)[:80].strip("_.") or "stream"
    out_headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="{dl_name}.mp4"' if want_download else "inline",
    }
    for h_name in ("Content-Length", "Content-Range"):
        val = upstream.headers.get(h_name)
        if val:
            out_headers[h_name] = val
    raw_mime = (upstream.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    media_type = raw_mime if raw_mime in _SAFE_STREAM_MIMES else "video/mp4"
    status_code = upstream.status_code if upstream.status_code in (200, 206) else 200

    if request.method == "HEAD":
        upstream.close()
        session.close()
        return Response(status_code=status_code, media_type=media_type, headers=out_headers)

    def stream_chunks():
        sent = 0
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    sent += len(chunk)
                    yield chunk
        except (requests.RequestException, OSError):
            return
        finally:
            if sent > 0:
                with contextlib.suppress(Exception):
                    _vod_traffic_recorder(vod_id, sent)
            upstream.close()
            session.close()

    return StreamingResponse(stream_chunks(), status_code=status_code, media_type=media_type, headers=out_headers)


# ----------------------------- Статика -----------------------------

STATIC_ALLOWED = {
    ".html", ".css", ".js", ".xml", ".png", ".jpg", ".jpeg",
    ".webp", ".svg", ".ico", ".mp4", ".webm", ".mkv", ".mov",
    ".webmanifest",
}
STATIC_EXACT_NAMES = {"CNAME", "robots.txt", "manifest.json"}
STATIC_BLOCKED_ROOTS = {
    "data", "recorder", "vods", ".git", ".github", ".venv", "venv", "__pycache__",
    "etc", "tests", ".local", ".cache", "brain", "scratch",
}

# Явный список не затрагивает API, файлы и несуществующие адреса.
_STATIC_PAGE_REDIRECTS = {"/index.html": "/", "/favicon.ico": "/favicon.png"}
for _page in ("watchlist", "gamelist", "setup", "wishlist", "danonsha", "wrapped", "suggest"):
    _STATIC_PAGE_REDIRECTS[f"/{_page}.html"] = f"/{_page}"
    _STATIC_PAGE_REDIRECTS[f"/{_page}/"] = f"/{_page}"
_STATIC_PAGE_REDIRECTS["/404.html"] = "/404"
_STATIC_PAGE_REDIRECTS["/404/"] = "/404"
_STATIC_PAGE_REDIRECTS["/recap"] = "/wrapped"
_STATIC_PAGE_REDIRECTS["/recap/"] = "/wrapped"
_STATIC_PAGE_REDIRECTS["/recap.html"] = "/wrapped"

_REDIRECTS_FILE = ROOT / "_redirects"
if _REDIRECTS_FILE.is_file():
    try:
        for _r_line in _REDIRECTS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            _r_line = _r_line.strip()
            if not _r_line or _r_line.startswith("#"):
                continue
            _r_parts = _r_line.split()
            if len(_r_parts) >= 2:
                _r_src, _r_dst = _r_parts[0].strip(), _r_parts[1].strip()
                if _r_src.startswith("/"):
                    _STATIC_PAGE_REDIRECTS[_r_src] = _r_dst
                    _clean_src = _r_src.rstrip("/")
                    if _clean_src:
                        _STATIC_PAGE_REDIRECTS[_clean_src] = _r_dst
                        _STATIC_PAGE_REDIRECTS[_clean_src + "/"] = _r_dst
    except OSError:
        pass


def resolve_static(full_path: str) -> Path | None:
    rel = (full_path or "").replace("\\", "/").lstrip("/")
    if not rel:
        rel = "index.html"
    elif rel.endswith("/"):
        trimmed = rel.rstrip("/")
        if trimmed and "." not in trimmed.split("/")[-1]:
            candidate_html = (ROOT / (trimmed + ".html")).resolve()
            try:
                candidate_html.relative_to(ROOT)
                if candidate_html.is_file():
                    rel = trimmed + ".html"
                else:
                    rel += "index.html"
            except Exception:
                return None
        else:
            rel += "index.html"
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None
    parts = rel.split("/")
    if any(p.startswith(".") for p in parts):
        return None
    if parts[0].lower() in STATIC_BLOCKED_ROOTS:
        return None
    path = (ROOT / rel).resolve()
    try:
        path.relative_to(ROOT)
    except Exception:
        return None
    # Страница рядом с одноимённым каталогом важнее каталога:
    # /danonsha -> danonsha.html, а не danonsha/index.html.
    if not path.suffix and path.name not in STATIC_EXACT_NAMES:
        sibling = path.with_name(path.name + ".html")
        if sibling.is_file():
            path = sibling
    if path.is_dir():
        path = path / "index.html"
    if not path.suffix and path.name not in STATIC_EXACT_NAMES and path.with_name(path.name + ".html").is_file():
        path = path.with_name(path.name + ".html")
    if path.name not in STATIC_EXACT_NAMES and path.suffix.lower() not in STATIC_ALLOWED:
        return None
    if not path.is_file():
        return None
    return path


@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
def static_file(full_path: str, request: Request) -> Response:
    target = _STATIC_PAGE_REDIRECTS.get("/" + full_path)
    if target is not None:
        query = request.url.query
        is_external = target.startswith(("http://", "https://"))
        dest = target
        if query:
            sep = "&" if ("?" in dest) else "?"
            dest += f"{sep}{query}"
        return RedirectResponse(dest, status_code=302 if is_external else 301)

    path = resolve_static(full_path)
    if not path:
        accept = request.headers.get("accept", "")
        has_static_ext = bool(Path(full_path).suffix)
        is_json_req = full_path.startswith("api/") or ("application/json" in accept and "text/html" not in accept)
        if is_json_req:
            return j({"error": "not found"}, 404)
        if has_static_ext and Path(full_path).suffix.lower() not in {".html", ".htm"}:
            return Response(b"Not Found", status_code=404, media_type="text/plain; charset=utf-8")
        err_page = ROOT / "404.html"
        if err_page.is_file():
            path = err_page
        else:
            return j({"error": "not found"}, 404)

    ext = path.suffix.lower()
    if ext == ".html":
        status = 404 if path.name.lower() == "404.html" else 200
        nonce = b64url(secrets.token_bytes(16))
        body = path.read_text(encoding="utf-8", errors="replace").replace("__CSP_NONCE__", nonce)
        encoded = body.encode("utf-8")
        headers = {
            "Cache-Control": "private, no-cache, no-store, must-revalidate" if status == 404 else "private, no-cache, no-transform",
            "Content-Length": str(len(encoded)),
        }
        # Панель управления, личный профиль и служебные страницы не индексируются.
        relative = path.relative_to(ROOT).as_posix()
        if path.name.lower() in _NOINDEX_PAGES or relative.startswith("danonsha/"):
            headers["X-Robots-Tag"] = "noindex, nofollow"
        headers.update(
            security_headers(
                nonce,
                is_https=is_https_request(request),
                allow_frame=_is_e2b_preview_request(request),
            )
        )
        if request.method == "HEAD":
            return Response(status_code=status, media_type=MIME[".html"], headers=headers)
        return Response(content=encoded, status_code=status, media_type=MIME[".html"], headers=headers)

    media_type = MIME.get(ext, "text/plain; charset=utf-8")
    try:
        st = path.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
    except OSError:
        etag = ""

    if path.name == "sw.js":
        cache_ctrl = "no-cache, no-store, must-revalidate"
    elif ext in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico", ".mp4", ".webm", ".mkv", ".mov"}:
        cache_ctrl = "public, max-age=2592000, stale-while-revalidate=86400"
    elif ext in {".webmanifest"} or path.name == "manifest.json":
        cache_ctrl = "public, max-age=86400, stale-while-revalidate=604800"
    elif ext in {".css", ".js"}:
        cache_ctrl = "public, max-age=86400, stale-while-revalidate=604800"
    else:
        cache_ctrl = "public, max-age=86400"

    if etag and (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache_ctrl})

    if ext in {".css", ".js", ".svg", ".xml", ".txt", ".webmanifest"} and st.st_size <= 2 * 1024 * 1024:
        raw_bytes = path.read_bytes()
        headers = {"Cache-Control": cache_ctrl, "Content-Length": str(len(raw_bytes))}
        if path.name == "sw.js":
            headers["Service-Worker-Allowed"] = "/"
        if etag:
            headers["ETag"] = etag
        if request.method == "HEAD":
            return Response(status_code=200, media_type=media_type, headers=headers)
        return Response(content=raw_bytes, status_code=200, media_type=media_type, headers=headers)

    extra_headers: dict[str, str] = {"Cache-Control": cache_ctrl}
    if etag:
        extra_headers["ETag"] = etag
    return FileResponse(path, media_type=media_type, headers=extra_headers)


def _start_auto_update_watcher() -> None:
    interval = max(60, AUTO_UPDATE_INTERVAL)

    def _loop() -> None:
        while True:
            time.sleep(interval)
            res = perform_github_update(force=False, allow_zip_fallback_on_api_error=False)
            if res.get("ok") and res.get("server_changed"):
                _reexec_current_process()

    t = threading.Thread(target=_loop, name="krafen-auto-updater", daemon=True)
    t.start()
    print(f"автообновление: фоновая проверка каждые {interval} сек.", flush=True)


def start_recorder() -> subprocess.Popen | None:
    script = ROOT / "recorder" / "recorder.py"
    if not script.is_file():
        print("recorder/recorder.py не найден — автозапись выключена", flush=True)
        return None
    env = os.environ.copy()
    env.setdefault("RECORD_DIR", str(RECORD_DIR))
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUNBUFFERED", "1")
    print("автозапись: запускаю recorder/recorder.py", flush=True)
    kwargs: dict[str, Any] = {
        "env": env,
        "cwd": str(ROOT),
    }
    if _HEADLESS_LOG_FH is not None:
        exe = Path(sys.executable).resolve()
        py_console = exe.with_name("python.exe")
        runner = str(py_console if py_console.is_file() else exe)
        kwargs["stdin"] = subprocess.DEVNULL
        kwargs["stdout"] = _HEADLESS_LOG_FH
        kwargs["stderr"] = _HEADLESS_LOG_FH
        kwargs["creationflags"] = _WIN_NO_WINDOW
    else:
        runner = sys.executable
    return subprocess.Popen([runner, str(script)], **kwargs)


def _handle_cli_flags(argv: list[str]) -> int | None:
    """Обрабатывает управляющие CLI-флаги до инициализации БД и запуска uvicorn."""
    if "--disable-cf-ech" in argv:
        idx = argv.index("--disable-cf-ech")
        return _disable_cloudflare_ech_cli(argv[idx + 1 :])
    for fast_flag in ("--stop", "--status", "--uninstall-autostart"):
        if fast_flag in argv:
            return _manage_autostart_cli(_CLI_MGMT_FLAGS[fast_flag])
    _maybe_run_startup_auto_update()
    for upd_flag in ("--install-autostart", "--restart"):
        if upd_flag in argv:
            return _manage_autostart_cli(_CLI_MGMT_FLAGS[upd_flag])
    return None


def main() -> None:
    global _ACTIVE_REC_PROC
    with contextlib.suppress(OSError):
        os.chdir(ROOT)
    _configure_stdio_utf8()
    cli_exit = _handle_cli_flags(sys.argv[1:])
    if cli_exit is not None:
        raise SystemExit(cli_exit)

    _configure_stdio_utf8(mirror_console_to_log=True)
    init_infrastructure()
    mode_label = "фоновый режим" if _HEADLESS_LOG_FH is not None else "консоль"
    print(f"\n=== [{time.strftime('%Y-%m-%d %H:%M:%S')}] запуск krafen ({mode_label}, PID {os.getpid()}) ===", flush=True)
    with contextlib.suppress(OSError):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        PID_FILE_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")
    if is_auto_update_enabled() and AUTO_UPDATE_INTERVAL > 0:
        _start_auto_update_watcher()
    if _ADMIN_PASSWORD_IS_PLACEHOLDER:
        print("ВНИМАНИЕ: ADMIN_PASSWORD оставлен как 'change-me' из примера — вход в админ-режим отключён до смены пароля", flush=True)
    elif not ADMIN_PASSWORD:
        print("ВНИМАНИЕ: ADMIN_PASSWORD не задан, вход в админ-режим отключён", flush=True)
    rec_proc = start_recorder() if _SETTINGS.recorder_enabled else None
    _ACTIVE_REC_PROC = rec_proc
    ssl_certfile = _SETTINGS.ssl_certfile
    ssl_keyfile = _SETTINGS.ssl_keyfile
    scheme_lbl = "https" if (ssl_certfile and ssl_keyfile) else "http"
    print(f"krafen server → {scheme_lbl}://{HOST}:{PORT}", flush=True)
    print(f"статика: {ROOT}", flush=True)
    print(f"база данных: {DB_PATH}", flush=True)
    print(f"папка записей: {RECORD_DIR}", flush=True)
    try:
        uvicorn.run(
            app,
            host=HOST,
            port=PORT,
            log_level="info",
            ssl_certfile=ssl_certfile,
            ssl_keyfile=ssl_keyfile,
        )
    finally:
        _ACTIVE_REC_PROC = None
        if _read_pid_file() == os.getpid():
            with contextlib.suppress(OSError):
                PID_FILE_PATH.unlink(missing_ok=True)
        if rec_proc and rec_proc.poll() is None:
            rec_proc.terminate()
            try:
                rec_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                rec_proc.kill()
            print("рекордер остановлен", flush=True)


if __name__ == "__main__":
    main()
