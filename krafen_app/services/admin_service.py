"""Административный сервис: обзор панели, аудит, кэш, ссылки, VOD-правки и системные логи."""

from __future__ import annotations

import contextlib
import os
import platform
import re
import shutil
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol

from krafen_app.config import (
    DEFAULT_PROFILE,
    Settings,
    is_auto_update_enabled,
    is_pterodactyl_env,
    resolve_github_token,
)
from krafen_app.core.cache import ApiCache
from krafen_app.security.url_safety import (
    check_single_external_url,
    text,
    unwrap_checkable_url,
)
from krafen_app.services.analytics_service import AnalyticsService
from krafen_app.services.collections_service import CollectionsService
from krafen_app.services.gdrive_service import GDriveService
from krafen_app.services.suggestions_service import SuggestionsService
from krafen_app.services.vod_service import VodService, is_contained_regular_file, is_safe_vod_name

LOG_REDACT_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9._~+/=-]{8,}|github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9_]+)",
    flags=re.IGNORECASE,
)


class AuthTokensPort(Protocol):
    def read_tokens(self) -> dict[str, Any]: ...
    def write_tokens(self, tokens: dict[str, Any]) -> None: ...


class KVStorePort(Protocol):
    def set(self, key: str, value: Any) -> None: ...
    def get(self, key: str, default: Any = None) -> Any: ...


def dir_usage_stats(directory: Path, pattern: str | tuple[str, ...] = "*") -> dict[str, int]:
    count = 0
    size_bytes = 0
    try:
        if directory.is_symlink() or not directory.is_dir():
            return {"count": 0, "bytes": 0}
    except OSError:
        return {"count": 0, "bytes": 0}

    patterns = (pattern,) if isinstance(pattern, str) else tuple(pattern)
    seen: set[Path] = set()
    with contextlib.suppress(OSError):
        for pat in patterns:
            for p in directory.glob(pat):
                if p in seen or p.name.startswith(".") or p.name.startswith(".tmp_"):
                    continue
                if not is_contained_regular_file(directory, p):
                    continue
                seen.add(p)
                count += 1
                with contextlib.suppress(OSError):
                    size_bytes += p.stat().st_size
    return {"count": count, "bytes": size_bytes}


def file_size_safe(path: Path) -> int:
    try:
        total = path.stat().st_size if path.is_file() else 0
        for suffix in ("-wal", "-shm"):
            side = Path(str(path) + suffix)
            if side.is_file():
                total += side.stat().st_size
        return total
    except OSError:
        return 0


def process_rss_bytes() -> int:
    status_file = Path("/proc/self/status")
    if status_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            for line in status_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import ctypes
            import sys
            from ctypes import wintypes

            if sys.platform == "win32":
                class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", wintypes.DWORD),
                        ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
                hproc = ctypes.windll.kernel32.GetCurrentProcess()
                if ctypes.windll.psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
                    return int(pmc.WorkingSetSize)
    with contextlib.suppress(Exception):
        import resource
        import sys

        rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return rss if sys.platform == "darwin" else rss * 1024
    return 0


class AdminService:
    """Агрегирует данные обзора админки и выполняет системные/эксплуатационные операции без SQL."""

    def __init__(
        self,
        *,
        settings_provider: Callable[[], Settings],
        analytics_service: AnalyticsService,
        collections_service: CollectionsService,
        suggestions_service: SuggestionsService,
        vod_service: VodService,
        gdrive_service: GDriveService,
        auth_repo: AuthTokensPort,
        kv_repo: KVStorePort,
        api_cache: ApiCache,
        rate_buckets_count_fn: Callable[[], int],
        recorder_alive_fn: Callable[[], bool],
        send_tg_message_fn: Callable[[str], tuple[bool, str]],
        vod_thumbnail_service: Any | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._settings_provider = settings_provider
        self._analytics = analytics_service
        self._collections = collections_service
        self._suggestions = suggestions_service
        self._vods = vod_service
        self._vod_thumbs = vod_thumbnail_service
        self._gdrive = gdrive_service
        self._auth = auth_repo
        self._kv = kv_repo
        self._api_cache = api_cache
        self._rate_buckets_count_fn = rate_buckets_count_fn
        self._recorder_alive_fn = recorder_alive_fn
        self._send_tg_message_fn = send_tg_message_fn
        self._now_fn = now_fn
        self._disk_cache = None

    def get_traffic_statistics(self, *, span_days: int, server_started_at: float) -> dict[str, Any]:
        return self._analytics.get_analytics_summary(
            span_days=span_days,
            server_started_at=server_started_at,
            flush=True,
        )

    def get_collections_summary(self, owner: str) -> dict[str, Any]:
        meta_rows = self._collections.get_meta_map(owner)
        wl_state = self._collections.read_list("watchlist", owner=owner)
        gl_state = self._collections.read_list("gamelist", owner=owner)
        st_state = self._collections.read_list("setup", owner=owner)
        ws_state = self._collections.read_list("wishlist", owner=owner)

        wl_items = wl_state["items"]
        gl_items = gl_state["items"]
        st_items = st_state["items"]
        ws_items = ws_state["items"]

        rated_games = [float(g.get("rating") or 0) for g in gl_items if float(g.get("rating") or 0) > 0]
        avg_game_rating = round(sum(rated_games) / len(rated_games), 2) if rated_games else 0.0
        rated_titles = [float(i.get("rating") or 0) for i in wl_items if float(i.get("rating") or 0) > 0]
        avg_title_rating = round(sum(rated_titles) / len(rated_titles), 2) if rated_titles else 0.0

        wl_tags: dict[str, int] = {}
        for item in wl_items:
            for tag in item.get("tags") or []:
                wl_tags[tag] = wl_tags.get(tag, 0) + 1
        gl_tags: dict[str, int] = {}
        for item in gl_items:
            for tag in item.get("tags") or []:
                gl_tags[tag] = gl_tags.get(tag, 0) + 1
        ws_tags: dict[str, int] = {}
        for item in ws_items:
            for tag in item.get("tags") or []:
                ws_tags[tag] = ws_tags.get(tag, 0) + 1

        def _top_tags(counter: dict[str, int], limit: int = 6) -> list[dict[str, Any]]:
            return [
                {"tag": tag, "count": count}
                for tag, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
            ]

        wish_budget: dict[str, float] = {"RUB": 0.0, "USD": 0.0, "EUR": 0.0}
        for w in ws_items:
            if w.get("status") != "bought":
                cur = w.get("currency") if w.get("currency") in wish_budget else "RUB"
                price_val = float(w.get("price") or 0)
                if price_val > 0:
                    wish_budget[cur] += price_val

        return {
            "total_items": len(wl_items) + len(gl_items) + len(st_items) + len(ws_items),
            "watchlist": {
                "total": len(wl_items),
                "revision": wl_state["revision"],
                "updated_at": meta_rows.get("watchlist", {}).get("updated_at", 0),
                "by_type": {
                    "anime": sum(1 for i in wl_items if i.get("type") == "anime"),
                    "movie": sum(1 for i in wl_items if i.get("type") == "movie"),
                    "series": sum(1 for i in wl_items if i.get("type") == "series"),
                },
                "by_status": {
                    "watched": sum(1 for i in wl_items if i.get("status") == "watched"),
                    "watching": sum(1 for i in wl_items if i.get("status") == "watching"),
                    "planned": sum(1 for i in wl_items if i.get("status") == "planned"),
                    "dropped": sum(1 for i in wl_items if i.get("status") == "dropped"),
                },
                "avg_rating": avg_title_rating,
                "rated_count": len(rated_titles),
                "reviews_count": sum(1 for i in wl_items if str(i.get("review") or "").strip()),
                "favorites": sum(1 for i in wl_items if i.get("favorite")),
                "top_tags": _top_tags(wl_tags),
            },
            "gamelist": {
                "total": len(gl_items),
                "revision": gl_state["revision"],
                "updated_at": meta_rows.get("gamelist", {}).get("updated_at", 0),
                "avg_rating": avg_game_rating,
                "reviews_count": sum(1 for i in gl_items if str(i.get("review") or "").strip()),
                "rated_count": len(rated_games),
                "favorites": sum(1 for i in gl_items if i.get("favorite")),
                "top_tags": _top_tags(gl_tags),
                "by_status": {
                    "completed": sum(1 for i in gl_items if i.get("status") == "completed"),
                    "playing": sum(1 for i in gl_items if i.get("status") == "playing"),
                    "paused": sum(1 for i in gl_items if i.get("status") == "paused"),
                    "wishlist": sum(1 for i in gl_items if i.get("status") == "wishlist"),
                    "dropped": sum(1 for i in gl_items if i.get("status") == "dropped"),
                },
            },
            "setup": {
                "total": len(st_items),
                "revision": st_state["revision"],
                "updated_at": meta_rows.get("setup", {}).get("updated_at", 0),
                "pc_count": sum(1 for i in st_items if i.get("group") == "pc"),
                "gear_count": sum(1 for i in st_items if i.get("group") == "gear"),
            },
            "wishlist": {
                "total": len(ws_items),
                "revision": ws_state["revision"],
                "updated_at": meta_rows.get("wishlist", {}).get("updated_at", 0),
                "by_status": {
                    "want": sum(1 for i in ws_items if i.get("status") == "want"),
                    "saving": sum(1 for i in ws_items if i.get("status") == "saving"),
                    "bought": sum(1 for i in ws_items if i.get("status") == "bought"),
                },
                "budget": {k: round(v, 2) for k, v in wish_budget.items()},
                "favorites": sum(1 for i in ws_items if i.get("favorite")),
                "tagged": sum(1 for i in ws_items if i.get("tags")),
                "top_tags": _top_tags(ws_tags),
            },
        }

    def get_vod_summary(self, vod_stat_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
        settings = self._settings_provider()
        all_vods = self._vods.list_vods(force_sync=False, include_hidden=True)
        enriched_vods: list[dict[str, Any]] = []
        tot_vod_plays = 0
        tot_vod_dls = 0
        tot_vod_bytes = 0
        for v in all_vods:
            vid = str(v.get("id") or "")
            vst = vod_stat_map.get(vid, {})
            plays = int(vst.get("plays") or 0)
            dls = int(vst.get("downloads") or 0)
            chats = int(vst.get("chat_loads") or 0)
            b_streamed = int(vst.get("bytes_streamed") or 0)
            tot_vod_plays += plays
            tot_vod_dls += dls
            tot_vod_bytes += b_streamed
            has_cached_thumb = self._vods.has_cached_thumb(vid)
            enriched_vods.append(
                {
                    "id": vid,
                    "source": v.get("source"),
                    "title": v.get("title"),
                    "orig_title": v.get("orig_title") or v.get("title"),
                    "custom_title": v.get("custom_title") or "",
                    "note": v.get("note") or "",
                    "orig_note": v.get("orig_note") or "",
                    "custom_note": v.get("custom_note") or "",
                    "hidden": bool(v.get("hidden")),
                    "game": v.get("game") or "",
                    "size_label": v.get("size_label") or "",
                    "duration_s": int(v.get("duration_s") or 0),
                    "has_chat": bool(v.get("has_chat")),
                    "has_cached_thumb": has_cached_thumb,
                    "thumb_url": v.get("thumb_url"),
                    "view_url": v.get("view_url") or "",
                    "plays": plays,
                    "downloads": dls,
                    "chat_loads": chats,
                    "bytes_streamed": b_streamed,
                    "last_played_at": int(vst.get("last_played_at") or 0),
                }
            )

        return {
            "total": len(enriched_vods),
            "visible_count": sum(1 for v in enriched_vods if not v["hidden"]),
            "hidden_count": sum(1 for v in enriched_vods if v["hidden"]),
            "gdrive_count": sum(1 for v in enriched_vods if v["source"] == "gdrive"),
            "local_count": sum(1 for v in enriched_vods if v["source"] == "local"),
            "total_plays": tot_vod_plays,
            "total_downloads": tot_vod_dls,
            "total_bytes_streamed": tot_vod_bytes,
            "last_sync_ts": int(self._gdrive.last_sync_ts or 0),
            "folder_id": settings.gdrive_folder_id,
            "folder_url": (
                f"https://drive.google.com/drive/folders/{settings.gdrive_folder_id}"
                if settings.gdrive_folder_id
                else ""
            ),
            "items": enriched_vods,
        }

    def get_storage_statistics(self) -> dict[str, Any]:
        settings = self._settings_provider()
        now = self._now_fn()
        enabled = getattr(settings, "vod_enabled", True)
        cached = self._disk_cache
        if not cached or now >= cached[0]:
            sizes = {"img_proxy": dir_usage_stats(settings.img_cache_dir, "img_*.*")}
            if enabled:
                sizes["vod_thumbs"] = dir_usage_stats(settings.thumb_cache_dir, "*.jpg")
                sizes["vod_chats"] = dir_usage_stats(settings.chat_cache_dir, ("*.jsonl", "*.vtt"))
            cached = self._disk_cache = (now + 120, sizes)
        return {
            "caches": {
                **cached[1],
                "api_mem_entries": self._api_cache.count_active(),
                "rate_buckets": self._rate_buckets_count_fn(),
            },
            "db_sizes": {
                "krafen_db": file_size_safe(settings.db_path),
                "auth_db": file_size_safe(settings.auth_db_path),
                "analytics_db": file_size_safe(settings.analytics_db_path),
                "server_log": file_size_safe(settings.headless_log_path),
            },
        }

    def get_system_health(self, db_sizes: dict[str, int] | None = None) -> dict[str, Any]:
        settings = self._settings_provider()
        disk_total, disk_used, disk_free = 0, 0, 0
        with contextlib.suppress(OSError):
            du = shutil.disk_usage(settings.data_dir)
            disk_total, disk_used, disk_free = int(du.total), int(du.used), int(du.free)

        load_1m = None
        if hasattr(os, "getloadavg"):
            with contextlib.suppress(OSError):
                load_1m = round(os.getloadavg()[0], 2)

        cur_sha = ""
        with contextlib.suppress(OSError):
            if settings.update_sha_path.is_file():
                cur_sha = settings.update_sha_path.read_text(encoding="utf-8").strip()[:12]

        sizes = db_sizes if db_sizes is not None else self.get_storage_statistics()["db_sizes"]
        auto_upd_enabled = is_auto_update_enabled(
            dotenv_values=settings.dotenv_values,
            auto_update_mode=settings.auto_update_mode,
            root=settings.root,
        )
        return {
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "pid": os.getpid(),
            "cpu_count": os.cpu_count() or 1,
            "load_1m": load_1m,
            "rss_bytes": process_rss_bytes(),
            "disk_total_bytes": disk_total,
            "disk_used_bytes": disk_used,
            "disk_free_bytes": disk_free,
            "disk_used_pct": round(disk_used * 100.0 / disk_total, 1) if disk_total > 0 else 0.0,
            "db_sizes": sizes,
            "is_pterodactyl": is_pterodactyl_env(settings.root),
            "auto_update_enabled": auto_upd_enabled,
            "auto_update_repo": f"{settings.auto_update_repo}@{settings.auto_update_branch}",
            "current_sha": cur_sha,
        }

    def get_integration_health(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        settings = self._settings_provider()
        now = self._now_fn()
        tokens = self._auth.read_tokens()

        rec_enabled = settings.recorder_enabled
        rec_alive = getattr(settings, "vod_enabled", True) and bool(self._recorder_alive_fn())
        rec_hb = self._kv.get("recorder_heartbeat")
        rec_hb_age = (now - float(rec_hb.get("ts") or 0)) if isinstance(rec_hb, dict) else None
        rec_hb_fresh = isinstance(rec_hb_age, (int, float)) and rec_hb_age < 900.0
        if rec_alive:
            rec_status = "ok"
            rec_detail = f"Активен (@{settings.recorder_channel})"
        elif rec_hb_fresh and isinstance(rec_hb, dict):
            rec_status = "ok"
            free_s = f"{float(rec_hb.get('free_gb') or 0):.1f} ГБ" if rec_hb.get("free_gb") else "—"
            rec_detail = (
                f"Домашний ПК · {rec_hb.get('state') or 'онлайн'} "
                f"({int(rec_hb_age // 60)}м назад) · диск {free_s}"
            )
        elif isinstance(rec_hb, dict) and rec_hb.get("ts"):
            rec_status = "warn"
            rec_detail = f"Домашний ПК офлайн > {max(15, int((rec_hb_age or 0) // 60))} мин"
        elif rec_enabled:
            rec_status = "warn"
            rec_detail = "Включён в .env, но процесс остановлен"
        else:
            rec_status = "muted"
            rec_detail = "Домашний ПК (настройте RECORDER_VPS_URL + RECORDER_TOKEN для статуса)"

        auto_upd_enabled = is_auto_update_enabled(
            dotenv_values=settings.dotenv_values,
            auto_update_mode=settings.auto_update_mode,
            root=settings.root,
        )
        gh_tok = resolve_github_token(settings.dotenv_values)

        integrations = [
            {
                "id": "admin_auth",
                "name": "Админ-защита и сессии",
                "status": "ok" if settings.admin_password else "error",
                "detail": (
                    "Пароль задан, HMAC + CSRF активны"
                    if settings.admin_password
                    else "Пароль не задан или равен change-me"
                ),
            },
            {
                "id": "public_origin",
                "name": "PUBLIC_ORIGIN",
                "status": "ok" if settings.public_origin else "warn",
                "detail": settings.public_origin or "Автоопределение по заголовку Host",
            },
            {
                "id": "spotify",
                "playback_enabled": self.spotify_playback_enabled(),
                "name": "Spotify Web API",
                "status": (
                    "ok"
                    if (settings.spotify_client_id and settings.spotify_client_secret and tokens.get("spotify_refresh_token"))
                    else ("warn" if (settings.spotify_client_id and settings.spotify_client_secret) else "muted")
                ),
                "detail": (
                    "Аккаунт привязан (живой трек активен)"
                    if tokens.get("spotify_refresh_token")
                    else ("Ключи есть, требуется привязка OAuth" if settings.spotify_client_id else "Не настроено (работает Last.fm)")
                ),
                "connected": bool(tokens.get("spotify_refresh_token")),
            },
            {
                "id": "listenbrainz",
                "name": "ListenBrainz (без API-ключа)",
                "status": "ok" if settings.listenbrainz_user else "muted",
                "detail": (
                    f"Профиль @{settings.listenbrainz_user}"
                    if settings.listenbrainz_user
                    else "LISTENBRAINZ_USER не указан"
                ),
            },
            {
                "id": "lastfm",
                "name": "Last.fm Scrobbler",
                "status": "ok" if settings.lastfm_api_key else "muted",
                "detail": f"Профиль @{settings.lastfm_user}" if settings.lastfm_api_key else "Ключ LASTFM_API_KEY не указан",
            },
            {
                "id": "twitch",
                "name": "Twitch Helix & IGDB",
                "status": "ok" if (settings.twitch_client_id and settings.twitch_client_secret) else "warn",
                "detail": f"Канал @{settings.twitch_channel}" if settings.twitch_client_id else "Ключи TWITCH_CLIENT_ID/SECRET не заданы",
            },
            {
                "id": "tmdb",
                "name": "TMDB + Shikimori",
                "status": "ok" if (settings.tmdb_access_token or settings.tmdb_api_key) else "warn",
                "detail": (
                    "Поиск фильмов, сериалов и аниме готов"
                    if (settings.tmdb_access_token or settings.tmdb_api_key)
                    else "Shikimori работает, TMDB без ключа"
                ),
            },
            {
                "id": "discord",
                "name": "Discord Виджет",
                "status": "ok" if settings.discord_invite_code else "muted",
                "detail": f"Инвайт discord.gg/{settings.discord_invite_code}" if settings.discord_invite_code else "Не задан код приглашения",
            },
            {
                "id": "gdrive",
                "name": "Google Drive VOD-архив",
                "status": "ok" if settings.gdrive_folder_id else "muted",
                "detail": (
                    f"Папка подключена ({'API v3' if settings.gdrive_api_key else 'публичный режим'})"
                    if settings.gdrive_folder_id
                    else "Папка не задана"
                ),
            },
            {
                "id": "github_update",
                "name": "Автообновление GitHub",
                "status": "ok" if auto_upd_enabled else "muted",
                "detail": (
                    f"Включено ({'токен задан' if gh_tok else 'публичный доступ'})"
                    if auto_upd_enabled
                    else "Отключено (локальная git-рабочая копия)"
                ),
            },
            {
                "id": "recorder",
                "name": "Рекордер стримов",
                "status": rec_status,
                "detail": rec_detail,
            },
            {
                "id": "tg_alerts",
                "name": "Telegram-алерты VPS",
                "status": "ok" if (settings.telegram_bot_token and settings.telegram_admin_chat_id) else "muted",
                "detail": (
                    f"Активны (порог диска < {settings.alert_min_free_gb:.1f} ГБ, 5xx и Drive)"
                    if (settings.telegram_bot_token and settings.telegram_admin_chat_id)
                    else "Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_ADMIN_CHAT_ID"
                ),
                "configured": bool(settings.telegram_bot_token and settings.telegram_admin_chat_id),
            },
        ]

        backup_info = {
            "last_tg_backup_ts": int(float(self._kv.get("last_tg_backup_ts") or 0)),
            "last_tg_backup_msk_day": str(self._kv.get("last_tg_backup_msk_day") or ""),
            "daily_enabled": bool(settings.tg_backup_daily),
            "telegram_configured": bool(settings.telegram_bot_token and settings.telegram_admin_chat_id),
        }
        return integrations, backup_info

    def get_suggestions_summary(self, *, limit: int = 60) -> list[dict[str, Any]]:
        return self._suggestions.list_pending(limit=limit)

    def get_audit_summary(self, analytics_summary: dict[str, Any] | None = None, *, limit: int = 60) -> list[dict[str, Any]]:
        if analytics_summary is not None and "audit_log" in analytics_summary:
            return list(analytics_summary["audit_log"])
        return self._analytics.get_audit_log(limit=limit)

    def get_overview(
        self,
        *,
        owner: str = DEFAULT_PROFILE,
        span_days: int = 14,
        server_started_at: float = 0.0,
    ) -> dict[str, Any]:
        span = max(7, min(90, int(span_days or 14)))
        analytics_data = self.get_traffic_statistics(span_days=span, server_started_at=server_started_at)
        collections_summary = self.get_collections_summary(owner)
        enabled = getattr(self._settings_provider(), "vod_enabled", True)
        vods_summary = self.get_vod_summary(analytics_data["vod_stat_map"]) if enabled else {}
        storage_stats = self.get_storage_statistics()
        system_health = self.get_system_health(db_sizes=storage_stats["db_sizes"])
        integrations, backup_info = self.get_integration_health()
        if not enabled:
            integrations = [row for row in integrations if row["id"] not in ("recorder", "gdrive")]
        sug_rows = self.get_suggestions_summary(limit=60)
        audit_rows = self.get_audit_summary(analytics_data)

        return {
            "ok": True,
            "span_days": span,
            "realtime": analytics_data["realtime"],
            "kpis": analytics_data["kpis"],
            "charts": analytics_data["charts"],
            "breakdowns": analytics_data["breakdowns"],
            "collections": collections_summary,
            "vods": vods_summary,
            "caches": storage_stats["caches"],
            "geo": analytics_data["geo"],
            "system": system_health,
            "integrations": integrations,
            "backup": backup_info,
            "suggestions": sug_rows,
            "audit_log": audit_rows,
        }

    # ---------- Бизнес-операции администрирования и предложки ----------

    def sync_vods(self) -> tuple[int, dict[str, Any], int]:
        folder_id = self._settings_provider().gdrive_folder_id
        if not folder_id:
            return 400, {"error": "gdrive_not_configured"}, 0
        self._gdrive.set_last_sync_ts(self._now_fn())
        self._gdrive.sync_folder(folder_id, force=True)
        vods = self._vods.list_vods(force_sync=False, include_hidden=True)
        return 200, {"ok": True, "count": len(vods)}, len(vods)

    def override_vod(self, body: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
        return self._vods.override_vod(body)

    def reset_vod_thumbs(self, raw_vod_id: Any) -> tuple[int, dict[str, Any], str]:
        if self._vod_thumbs is not None:
            return self._vod_thumbs.reset_thumbnail(raw_vod_id)
        target = text(raw_vod_id, 160)
        if target == "all":
            status, body, detail = self._vods.reset_vod_thumbs("all")
        elif not is_safe_vod_name(target):
            return 400, {"error": "invalid_vod_id"}, ""
        else:
            with self._vods.get_thumb_lock(target):
                status, body, detail = self._vods.reset_vod_thumbs(target)
        if status == 200:
            self._api_cache.invalidate("vods")
        return status, body, detail

    def clear_cache(self, raw_target: Any) -> dict[str, Any]:
        settings = self._settings_provider()
        self._disk_cache = None
        target = text(raw_target, 40) or "api"
        freed_bytes = 0
        removed_files = 0

        def _purge_dir(directory: Path, pattern: str | tuple[str, ...]) -> None:
            nonlocal freed_bytes, removed_files
            try:
                if directory.is_symlink() or not directory.is_dir():
                    return
                dir_res = directory.resolve()
                rec_res = settings.record_dir.resolve()
                # Никогда не очищаем исходную папку записей RECORD_DIR и её подкаталоги.
                if dir_res == rec_res or dir_res.is_relative_to(rec_res):
                    return
            except OSError:
                return

            patterns = (pattern,) if isinstance(pattern, str) else tuple(pattern)
            seen: set[Path] = set()
            for pat in patterns:
                for p in directory.glob(pat):
                    if p in seen or p.name.startswith(".") or p.name.startswith(".tmp_"):
                        continue
                    if not is_contained_regular_file(directory, p):
                        continue
                    seen.add(p)
                    with contextlib.suppress(OSError):
                        freed_bytes += p.stat().st_size
                        p.unlink()
                        removed_files += 1

        if target in ("api", "all_caches"):
            removed_files += self._api_cache.clear()
            self._collections.invalidate_cache()
        if target in ("img", "all_caches"):
            _purge_dir(settings.img_cache_dir, "img_*.*")
        if getattr(settings, "vod_enabled", True) and target in ("thumbs", "all_caches"):
            _purge_dir(settings.thumb_cache_dir, "*.jpg")
            self._api_cache.invalidate("vods")
        if getattr(settings, "vod_enabled", True) and target in ("chats", "all_caches"):
            _purge_dir(settings.chat_cache_dir, ("*.jsonl", "*.vtt"))
            self._api_cache.invalidate("vods")
        if target == "analytics":
            self._analytics.clear_analytics()

        return {"ok": True, "target": target, "removed": removed_files, "freed_bytes": freed_bytes}

    def test_telegram_alert(self) -> tuple[int, dict[str, Any], str]:
        settings = self._settings_provider()
        if not settings.telegram_bot_token or not settings.telegram_admin_chat_id:
            return 400, {"ok": False, "error": "telegram_not_configured"}, ""
        ok, detail = self._send_tg_message_fn(
            "[krafen.me] Тестовый алерт из /admin: Telegram-уведомления VPS работают."
        )
        if not ok:
            return 502, {"ok": False, "error": detail}, detail
        return 200, {"ok": True}, detail

    def check_all_links(self) -> dict[str, Any]:
        field_map = {
            "watchlist": ("poster",),
            "gamelist": ("cover",),
            "setup": ("link",),
            "wishlist": ("link", "image"),
        }
        refs_by_url: dict[str, list[dict[str, str]]] = {}
        total_items = 0

        for owner in ("krafen", "danonsha"):
            for coll, fields in field_map.items():
                state = self._collections.read_list(coll, owner=owner)
                items = state.get("items") or []
                total_items += len(items)
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_title = text(item.get("title") or item.get("name"), 140) or "Без названия"
                    for fld in fields:
                        target_url = unwrap_checkable_url(item.get(fld))
                        if not target_url:
                            continue
                        refs_by_url.setdefault(target_url, []).append(
                            {
                                "collection": coll,
                                "owner": owner,
                                "title": item_title,
                                "field": fld,
                            }
                        )

        unique_urls = list(refs_by_url.keys())[:250]
        results: dict[str, dict[str, Any]] = {}
        if unique_urls:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for url_str, res in zip(unique_urls, pool.map(check_single_external_url, unique_urls)):
                    results[url_str] = res

        broken: list[dict[str, Any]] = []
        for url_str in unique_urls:
            res = results.get(url_str) or {}
            if res.get("ok"):
                continue
            for ref in refs_by_url.get(url_str, []):
                broken.append(
                    {
                        **ref,
                        "url": url_str[:300],
                        "status": int(res.get("status") or 0),
                        "reason": str(res.get("reason") or "Ошибка"),
                    }
                )
                if len(broken) >= 200:
                    break
            if len(broken) >= 200:
                break

        return {
            "ok": True,
            "total_items": total_items,
            "unique_urls": len(unique_urls),
            "broken_count": len(broken),
            "broken": broken,
        }

    def spotify_playback_enabled(self) -> bool:
        return self._kv.get("spotify_playback_enabled", True) is not False

    def set_spotify_playback(self, enabled: bool) -> None:
        self._kv.set("spotify_playback_enabled", enabled)
        self._api_cache.invalidate("spotify", "spotify_recent", "spotify_stale")

    def disconnect_spotify(self) -> dict[str, Any]:
        tokens = self._auth.read_tokens()
        tokens.pop("spotify_refresh_token", None)
        self._auth.write_tokens(tokens)
        self._api_cache.invalidate("spotify", "spotify_now", "spotify_recent", "spotify_stale", "lastfm")
        return {"ok": True}

    def read_logs(self, lines: int = 150) -> dict[str, Any]:
        log_path = self._settings_provider().headless_log_path
        max_lines = max(20, min(600, int(lines or 150)))
        if not log_path.is_file():
            return {"ok": True, "exists": False, "size_bytes": 0, "lines": []}
        try:
            st_size = log_path.stat().st_size
            with open(log_path, "rb") as fh:
                if st_size > 196_608:
                    fh.seek(-196_608, os.SEEK_END)
                raw_tail = fh.read().decode("utf-8", errors="replace")
            tail_lines = [LOG_REDACT_RE.sub("[REDACTED]", ln) for ln in raw_tail.splitlines()[-max_lines:]]
            return {"ok": True, "exists": True, "size_bytes": st_size, "lines": tail_lines}
        except OSError:
            return {"ok": True, "exists": False, "size_bytes": 0, "lines": []}
