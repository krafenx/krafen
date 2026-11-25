"""Административный сервис: обзор панели, аудит, кэш, ссылки, VOD-правки, предложка, импорт и логи."""

from __future__ import annotations

import contextlib
import csv
import json
import os
import platform
import re
import shutil
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from krafen_app.config import (
    DEFAULT_PROFILE,
    LIST_SPECS,
    VALID_TYPES,
    Settings,
    is_auto_update_enabled,
    is_pterodactyl_env,
    resolve_github_token,
)
from krafen_app.repositories.suggestions_repository import SuggestionsRepository
from krafen_app.security.url_safety import (
    check_single_external_url,
    clean_url,
    text,
    unwrap_checkable_url,
)
from krafen_app.services.analytics_service import AnalyticsService
from krafen_app.services.collections_service import (
    CollectionsService,
    normalize_gamelist_item,
    normalize_watchlist_item,
    safe_int,
)

LOG_REDACT_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9._~+/=-]{8,}|github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9_]+)",
    flags=re.IGNORECASE,
)


class AuthTokensPort(Protocol):
    def read_tokens(self) -> dict[str, Any]: ...
    def write_tokens(self, tokens: dict[str, Any]) -> None: ...


class KVStorePort(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def read_vod_overrides(self) -> dict[str, dict[str, Any]]: ...
    def write_vod_overrides(self, overrides: dict[str, dict[str, Any]]) -> None: ...


def dir_usage_stats(directory: Path, pattern: str = "*") -> dict[str, int]:
    count = 0
    size_bytes = 0
    if not directory.is_dir():
        return {"count": 0, "bytes": 0}
    with contextlib.suppress(OSError):
        for p in directory.glob(pattern):
            if p.is_file() and not p.name.startswith(".tmp_"):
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


def _year_from(value: Any) -> str:
    match = re.search(r"\d{4}", str(value or ""))
    return match.group(0) if match else "-"


def parse_import_rows(target: str, raw_text: str) -> list[dict[str, Any]]:
    raw = (raw_text or "").strip()
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    status_wl_map = {
        "completed": "watched",
        "watched": "watched",
        "просмотрено": "watched",
        "2": "watched",
        "planned": "planned",
        "plan_to_watch": "planned",
        "watching": "planned",
        "в планах": "planned",
        "1": "planned",
        "0": "planned",
        "dropped": "dropped",
        "брошено": "dropped",
        "4": "dropped",
    }
    status_gl_map = {
        "completed": "completed",
        "played": "completed",
        "пройдено": "completed",
        "playing": "playing",
        "играю": "playing",
        "paused": "paused",
        "on_hold": "paused",
        "dropped": "dropped",
        "брошено": "dropped",
        "wishlist": "wishlist",
        "planned": "wishlist",
        "в планах": "wishlist",
    }

    if raw.startswith(("[", "{")):
        try:
            parsed = json.loads(raw)
            rows = (
                parsed
                if isinstance(parsed, list)
                else (
                    parsed.get("items")
                    or parsed.get("response", {}).get("games")
                    or parsed.get("games")
                    or []
                )
            )
            if isinstance(rows, list):
                for row in rows[:250]:
                    if not isinstance(row, dict):
                        continue
                    anime_obj = row.get("anime") if isinstance(row.get("anime"), dict) else {}
                    title = text(
                        row.get("title") or row.get("name") or anime_obj.get("name") or row.get("target_title"),
                        180,
                    )
                    if not title:
                        continue
                    title_ru = text(row.get("titleRu") or anime_obj.get("russian"), 180)
                    raw_st = str(row.get("status") or "").strip().lower()
                    if target == "gamelist":
                        playtime = int(row.get("playtime_forever") or 0)
                        st = status_gl_map.get(raw_st) or ("completed" if playtime >= 120 else "wishlist")
                    else:
                        st = status_wl_map.get(raw_st) or "planned"
                    raw_type = str(
                        row.get("type")
                        or ("anime" if anime_obj else ("game" if target == "gamelist" else "movie"))
                    ).lower()
                    out.append(
                        {
                            "title": title,
                            "titleRu": title_ru or None,
                            "year": text(row.get("year"), 10) or _year_from(anime_obj.get("aired_on")) or "-",
                            "type": raw_type,
                            "status": st,
                            "rating": float(row.get("score") or row.get("rating") or 0),
                            "poster": clean_url(row.get("poster") or row.get("cover") or row.get("image")),
                        }
                    )
                return out
        except Exception:
            pass

    if "<anime>" in raw.lower():
        try:
            root_xml = ET.fromstring(raw)
            for node in root_xml.findall(".//anime")[:250]:
                t_el = node.find("series_title") or node.find("title")
                s_el = node.find("my_status")
                sc_el = node.find("my_score")
                title = text(t_el.text if t_el is not None else "", 180)
                if not title:
                    continue
                st_raw = str((s_el.text if s_el is not None else "") or "").strip().lower()
                st = status_wl_map.get(st_raw, "planned")
                rating = safe_int(sc_el.text if sc_el is not None else 0, 0)
                out.append({"title": title, "year": "-", "type": "anime", "status": st, "rating": rating})
            if out:
                return out
        except Exception:
            pass

    lines = [ln for ln in raw.splitlines() if ln.strip()][:250]
    if lines and ("," in lines[0] or ";" in lines[0]):
        delim = ";" if lines[0].count(";") > lines[0].count(",") else ","
        reader = csv.reader(lines, delimiter=delim)
        for row_idx, cols in enumerate(reader):
            if not cols or not cols[0].strip():
                continue
            first_low = cols[0].strip().lower()
            if row_idx == 0 and first_low in {"title", "name", "название"}:
                continue
            title = text(cols[0], 180)
            col1 = text(cols[1], 24).lower() if len(cols) > 1 else ""
            col2 = text(cols[2], 24).lower() if len(cols) > 2 else ""
            col3 = cols[3].strip() if len(cols) > 3 else "0"
            col4 = text(cols[4], 10) if len(cols) > 4 else "-"
            if target == "gamelist":
                st = status_gl_map.get(col1) or status_gl_map.get(col2) or "completed"
                out.append({"title": title, "type": "game", "status": st, "rating": col3, "year": col4 or "-"})
            else:
                tp = col1 if col1 in VALID_TYPES else "movie"
                st = status_wl_map.get(col2) or status_wl_map.get(col1) or "watched"
                out.append({"title": title, "type": tp, "status": st, "rating": col3, "year": col4 or "-"})
        return out

    for ln in lines:
        out.append(
            {
                "title": text(ln, 180),
                "type": "game" if target == "gamelist" else "movie",
                "status": "wishlist" if target == "gamelist" else "planned",
                "rating": 0,
                "year": "-",
            }
        )
    return out


class AdminService:
    """Агрегирует данные обзора админки и выполняет бизнес-операции администрирования без SQL."""

    def __init__(
        self,
        *,
        settings_provider: Callable[[], Settings],
        analytics_service: AnalyticsService,
        collections_service: CollectionsService,
        suggestions_repo: SuggestionsRepository,
        auth_repo: AuthTokensPort,
        kv_repo: KVStorePort,
        api_cache: dict[str, tuple[float, int, dict[str, Any]]],
        api_cache_lock: threading.Lock,
        rate_buckets_count_fn: Callable[[], int],
        list_vods_fn: Callable[..., list[dict[str, Any]]],
        vod_cache_stem_fn: Callable[[str], str],
        sync_drive_vods_fn: Callable[[str, bool], None],
        drive_sync_ts_provider: Callable[[], float],
        set_drive_sync_ts_fn: Callable[[float], None],
        recorder_alive_fn: Callable[[], bool],
        safe_name_fn: Callable[[str], bool],
        send_tg_message_fn: Callable[[str], tuple[bool, str]],
        maybe_send_tg_alert_fn: Callable[..., bool],
        search_igdb_fn: Callable[[str], Any] | None = None,
        search_shikimori_fn: Callable[[str], Any] | None = None,
        search_tmdb_fn: Callable[[str, str], Any] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._settings_provider = settings_provider
        self._analytics = analytics_service
        self._collections = collections_service
        self._suggestions = suggestions_repo
        self._auth = auth_repo
        self._kv = kv_repo
        self._api_cache = api_cache
        self._api_cache_lock = api_cache_lock
        self._rate_buckets_count_fn = rate_buckets_count_fn
        self._list_vods_fn = list_vods_fn
        self._vod_cache_stem_fn = vod_cache_stem_fn
        self._sync_drive_vods_fn = sync_drive_vods_fn
        self._drive_sync_ts_provider = drive_sync_ts_provider
        self._set_drive_sync_ts_fn = set_drive_sync_ts_fn
        self._recorder_alive_fn = recorder_alive_fn
        self._safe_name_fn = safe_name_fn
        self._send_tg_message_fn = send_tg_message_fn
        self._maybe_send_tg_alert_fn = maybe_send_tg_alert_fn
        self._search_igdb_fn = search_igdb_fn
        self._search_shikimori_fn = search_shikimori_fn
        self._search_tmdb_fn = search_tmdb_fn
        self._now_fn = now_fn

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
        all_vods = self._list_vods_fn(force_sync=False, include_hidden=True)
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
            stem = self._vod_cache_stem_fn(vid)
            has_cached_thumb = (settings.thumb_cache_dir / f"thumb_{stem}.jpg").is_file()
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
            "last_sync_ts": int(self._drive_sync_ts_provider() or 0),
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
        with self._api_cache_lock:
            api_cache_count = sum(1 for exp, _, _ in self._api_cache.values() if exp > now)
        return {
            "caches": {
                "vod_thumbs": dir_usage_stats(settings.thumb_cache_dir, "thumb_*.jpg"),
                "vod_chats": dir_usage_stats(settings.chat_cache_dir, "chat_*.jsonl"),
                "img_proxy": dir_usage_stats(settings.img_cache_dir, "img_*.*"),
                "api_mem_entries": api_cache_count,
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

        rec_enabled = os.environ.get("RECORDER") == "1"
        rec_alive = bool(self._recorder_alive_fn())
        rec_hb = self._kv.get("recorder_heartbeat")
        rec_hb_age = (now - float(rec_hb.get("ts") or 0)) if isinstance(rec_hb, dict) else None
        rec_hb_fresh = isinstance(rec_hb_age, (int, float)) and rec_hb_age < 900.0
        if rec_alive:
            rec_status = "ok"
            rec_detail = f"Активен (@{os.environ.get('RECORDER_CHANNEL', 'danonsha')})"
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
        vods_summary = self.get_vod_summary(analytics_data["vod_stat_map"])
        storage_stats = self.get_storage_statistics()
        system_health = self.get_system_health(db_sizes=storage_stats["db_sizes"])
        integrations, backup_info = self.get_integration_health()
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
        self._set_drive_sync_ts_fn(self._now_fn())
        self._sync_drive_vods_fn(folder_id, True)
        vods = self._list_vods_fn(force_sync=False, include_hidden=True)
        return 200, {"ok": True, "count": len(vods)}, len(vods)

    def override_vod(self, body: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
        vod_id = text(body.get("vod_id"), 160)
        if not self._safe_name_fn(vod_id):
            return 400, {"error": "invalid_vod_id"}, ""

        overrides = self._kv.read_vod_overrides()
        if body.get("reset"):
            overrides.pop(vod_id, None)
            self._kv.write_vod_overrides(overrides)
            return 200, {"ok": True, "vod_id": vod_id, "override": None}, f"Сброшены правки VOD {vod_id}"

        custom_title = text(body.get("custom_title"), 260)
        custom_note = text(body.get("custom_note"), 180)
        hidden = bool(body.get("hidden"))
        if not custom_title and not custom_note and not hidden:
            overrides.pop(vod_id, None)
        else:
            overrides[vod_id] = {
                "custom_title": custom_title,
                "custom_note": custom_note,
                "hidden": hidden,
                "updated_at": int(self._now_fn()),
            }
        self._kv.write_vod_overrides(overrides)
        detail = f"VOD {vod_id}: hidden={hidden}, note={bool(custom_note)}, title={bool(custom_title)}"
        return 200, {"ok": True, "vod_id": vod_id, "override": overrides.get(vod_id)}, detail

    def reset_vod_thumbs(self, raw_vod_id: Any) -> tuple[int, dict[str, Any], str]:
        thumb_dir = self._settings_provider().thumb_cache_dir
        target = text(raw_vod_id, 160)
        removed = 0
        if target == "all":
            if thumb_dir.is_dir():
                for p in thumb_dir.glob("thumb_*.jpg"):
                    with contextlib.suppress(OSError):
                        p.unlink()
                        removed += 1
            return 200, {"ok": True, "removed": removed}, f"Сброшены все превью ({removed} шт.)"

        if not self._safe_name_fn(target):
            return 400, {"error": "invalid_vod_id"}, ""
        stem = self._vod_cache_stem_fn(target)
        tpath = thumb_dir / f"thumb_{stem}.jpg"
        if tpath.is_file():
            with contextlib.suppress(OSError):
                tpath.unlink()
                removed = 1
        return 200, {"ok": True, "removed": removed}, f"Сброшено превью {target}"

    def clear_cache(self, raw_target: Any) -> dict[str, Any]:
        settings = self._settings_provider()
        target = text(raw_target, 40) or "api"
        freed_bytes = 0
        removed_files = 0

        def _purge_dir(directory: Path, pattern: str) -> None:
            nonlocal freed_bytes, removed_files
            if not directory.is_dir():
                return
            for p in directory.glob(pattern):
                if p.is_file():
                    with contextlib.suppress(OSError):
                        freed_bytes += p.stat().st_size
                        p.unlink()
                        removed_files += 1

        if target in ("api", "all_caches"):
            with self._api_cache_lock:
                removed_files += len(self._api_cache)
                self._api_cache.clear()
            self._collections.invalidate_cache()
        if target in ("img", "all_caches"):
            _purge_dir(settings.img_cache_dir, "img_*.*")
        if target in ("thumbs", "all_caches"):
            _purge_dir(settings.thumb_cache_dir, "thumb_*.jpg")
        if target in ("chats", "all_caches"):
            _purge_dir(settings.chat_cache_dir, "chat_*.jsonl")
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

    def create_public_suggestion(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_kind = text(body.get("kind"), 24).lower()
        if raw_kind and raw_kind not in {"movie", "game", "other"}:
            return 400, {"error": "invalid_kind"}
        kind = raw_kind or "other"
        title = text(body.get("title"), 180)
        if len(title) < 2:
            return 400, {"error": "title_too_short"}
        raw_mt = re.sub(r"[^a-zа-яё0-9 _/-]", "", text(body.get("media_type"), 32).lower()).strip()
        if kind == "game":
            media_type = "game"
        elif kind == "movie":
            media_type = raw_mt if raw_mt in {"movie", "series", "anime"} else "movie"
        else:
            media_type = raw_mt or "other"
        title_ru = text(body.get("title_ru"), 180)
        year = text(body.get("year"), 16) or "-"
        ext_id = text(body.get("ext_id"), 64)
        image = clean_url(body.get("image")) or ""
        raw_link = text(body.get("link"), 500)
        link = ""
        if raw_link:
            parsed_link = urlsplit(raw_link)
            if (
                parsed_link.scheme not in {"http", "https"}
                or not parsed_link.netloc
                or any(ch in raw_link for ch in ("\r", "\n", "\t", " ", "<", ">", '"', "'"))
            ):
                return 400, {"error": "invalid_link"}
            link = raw_link
        note = text(body.get("note"), 260)
        author = text(body.get("author"), 48) or "аноним"
        now_i = int(self._now_fn())

        self._suggestions.create(
            kind=kind,
            ext_id=ext_id,
            title=title,
            title_ru=title_ru,
            year=year,
            media_type=media_type,
            image=image,
            note=note,
            author=author,
            link=link,
            created_at=now_i,
        )
        self._maybe_send_tg_alert_fn(
            "new_suggestion",
            f"[krafen.me] Новая предложка ({media_type}): {title}"
            + (f" ({year})" if year and year != "-" else "")
            + f" от {author}"
            + (f"\nСсылка: {link}" if link else "")
            + (f"\nКоммент: {note}" if note else ""),
            cooldown_s=60.0,
        )
        return 200, {"ok": True}

    def resolve_suggestion(
        self,
        body: dict[str, Any],
        *,
        owner: str,
    ) -> tuple[int, dict[str, Any], str]:
        sug_id = safe_int(body.get("id"), 0)
        action = text(body.get("action"), 16).lower()
        if sug_id <= 0 or action not in {"accept", "reject"}:
            return 400, {"error": "invalid_request"}, ""

        new_status = "accepted" if action == "accept" else "rejected"
        sug = self._suggestions.resolve(sug_id, new_status)
        if sug is None:
            return 404, {"error": "not_found"}, ""

        if action == "accept" and sug["kind"] in {"game", "movie"}:
            target_col = "gamelist" if sug["kind"] == "game" else "watchlist"
            state = self._collections.read_list(target_col, use_cache=False, owner=owner)
            items = list(state.get("items") or [])
            norm_title = re.sub(r"\s+", " ", str(sug["title"] or "").strip().lower())
            exists = any(
                re.sub(r"\s+", " ", str(x.get("title") or "").strip().lower()) == norm_title
                for x in items
            )
            if not exists:
                now_ms = int(self._now_fn() * 1000)
                if target_col == "gamelist":
                    new_item = normalize_gamelist_item(
                        {
                            "id": sug.get("ext_id") or f"sug_{sug_id}_{now_ms}",
                            "title": sug["title"],
                            "year": sug.get("year") or "-",
                            "status": "wishlist",
                            "rating": 0,
                            "review": f"Предложено: {sug.get('author') or 'зритель'}. {sug.get('note') or ''}".strip(),
                            "cover": sug.get("image") or None,
                            "genres": [],
                            "platforms": [],
                            "addedAt": now_ms,
                            "updatedAt": now_ms,
                        }
                    )
                else:
                    new_item = normalize_watchlist_item(
                        {
                            "id": sug.get("ext_id") or f"sug_{sug_id}_{now_ms}",
                            "title": sug["title"],
                            "titleRu": sug.get("title_ru") or None,
                            "year": sug.get("year") or "-",
                            "type": sug.get("media_type") if sug.get("media_type") in VALID_TYPES else "movie",
                            "status": "planned",
                            "poster": sug.get("image") or None,
                            "rating": 0,
                            "review": f"Предложено: {sug.get('author') or 'зритель'}. {sug.get('note') or ''}".strip(),
                            "addedAt": now_ms,
                            "updatedAt": now_ms,
                        }
                    )
                if new_item:
                    items.insert(0, new_item)
                    self._collections.update_list_atomic(target_col, int(state["revision"]), items, owner=owner)

        detail = f"#{sug_id} {action}: {sug.get('title')}"
        return 200, {"ok": True}, detail

    def import_list(
        self,
        body: dict[str, Any],
        *,
        owner: str,
    ) -> tuple[int, dict[str, Any], str]:
        target = text(body.get("target"), 20).lower()
        if target not in {"watchlist", "gamelist"}:
            return 400, {"error": "invalid_target"}, ""
        raw = str(body.get("raw") or "")
        enrich = bool(body.get("enrich", True))
        parsed = parse_import_rows(target, raw)
        if not parsed:
            return 400, {"error": "empty_or_unrecognized"}, ""

        state = self._collections.read_list(target, use_cache=False, owner=owner)
        existing_items = list(state.get("items") or [])
        seen_titles = {re.sub(r"\s+", " ", str(i.get("title") or "").strip().lower()) for i in existing_items}

        added_items: list[dict[str, Any]] = []
        skipped = 0
        enriched_cnt = 0
        now_ms = int(self._now_fn() * 1000)

        for idx, row in enumerate(parsed):
            t_clean = text(row.get("title"), 180)
            t_norm = re.sub(r"\s+", " ", t_clean.lower())
            if not t_clean or t_norm in seen_titles:
                skipped += 1
                continue
            seen_titles.add(t_norm)
            poster = row.get("poster")
            year_v = row.get("year") or "-"
            title_ru = row.get("titleRu")
            ext_id = f"imp_{target}_{now_ms}_{idx}"

            if enrich and not poster and enriched_cnt < 15:
                try:
                    resp = None
                    if target == "gamelist" and self._search_igdb_fn is not None:
                        resp = self._search_igdb_fn(t_clean)
                    elif row.get("type") == "anime" and self._search_shikimori_fn is not None:
                        resp = self._search_shikimori_fn(t_clean)
                    elif self._search_tmdb_fn is not None:
                        tp = row.get("type") if row.get("type") in {"movie", "series"} else "movie"
                        resp = self._search_tmdb_fn(t_clean, tp)
                    if resp is not None and getattr(resp, "status_code", 500) == 200:
                        res_data = json.loads(resp.body.decode("utf-8"))
                        first = (res_data.get("results") or [None])[0]
                        if isinstance(first, dict):
                            ext_id = first.get("id") or ext_id
                            poster = first.get("cover") or first.get("poster") or poster
                            year_v = first.get("year") or year_v
                            title_ru = first.get("titleRu") or title_ru
                            enriched_cnt += 1
                except Exception:
                    pass

            if target == "gamelist":
                norm_item = normalize_gamelist_item(
                    {
                        "id": ext_id,
                        "title": t_clean,
                        "year": year_v,
                        "status": row.get("status") or "wishlist",
                        "rating": row.get("rating") or 0,
                        "review": "",
                        "cover": poster,
                        "addedAt": now_ms + idx,
                        "updatedAt": now_ms + idx,
                    }
                )
            else:
                norm_item = normalize_watchlist_item(
                    {
                        "id": ext_id,
                        "title": t_clean,
                        "titleRu": title_ru,
                        "year": year_v,
                        "type": row.get("type") if row.get("type") in VALID_TYPES else "movie",
                        "status": row.get("status") or "planned",
                        "poster": poster,
                        "rating": row.get("rating") or 0,
                        "review": "",
                        "addedAt": now_ms + idx,
                        "updatedAt": now_ms + idx,
                    }
                )
            if norm_item:
                added_items.append(norm_item)

        if added_items:
            merged = (added_items + existing_items)[: LIST_SPECS[target]["max_items"]]
            self._collections.update_list_atomic(target, int(state["revision"]), merged, owner=owner)

        detail = f"{owner}/{target}: +{len(added_items)}, skip {skipped}"
        return 200, {"ok": True, "added": len(added_items), "skipped": skipped, "enriched": enriched_cnt}, detail

    def disconnect_spotify(self) -> dict[str, Any]:
        tokens = self._auth.read_tokens()
        tokens.pop("spotify_refresh_token", None)
        self._auth.write_tokens(tokens)
        with self._api_cache_lock:
            for key in ("spotify", "spotify_now", "spotify_recent", "lastfm"):
                self._api_cache.pop(key, None)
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
