"""Сервис аналитики, буферизованной телеметрии, посещаемости, GeoIP-агрегатов и аудита."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import urlsplit

from krafen_app.integrations.geoip import COUNTRY_LABELS
from krafen_app.repositories.analytics_repository import AnalyticsRepository
from krafen_app.security.url_safety import text

# Offsets after the original 13 daily counters, in flush_aggregates order.
_MUSIC_COUNTERS = {"spotify": 13, "lastfm": 14, "listenbrainz": 15, "covers": 16}


def _error_counter(path: str) -> int:
    route = path.rstrip("/")
    if route in ("/api/spotify/auth", "/api/spotify/callback"):
        return _MUSIC_COUNTERS["spotify"]
    if route.startswith(("/api/music-cover/", "/api/music-art/")):
        return _MUSIC_COUNTERS["covers"]
    if route in ("/api/spotify", "/api/lastfm", "/api/listenbrainz"):
        return _MUSIC_COUNTERS[route.rsplit("/", 1)[1]]
    return 9  # General 5xx


TRACKED_PAGES: dict[str, tuple[str, str]] = {
    "/": ("/", "Главная"),
    "/index.html": ("/", "Главная"),
    "/watchlist": ("/watchlist", "Watchlist"),
    "/watchlist.html": ("/watchlist", "Watchlist"),
    "/gamelist": ("/gamelist", "Gamelist"),
    "/gamelist.html": ("/gamelist", "Gamelist"),
    "/setup": ("/setup", "Setup"),
    "/setup.html": ("/setup", "Setup"),
    "/wishlist": ("/wishlist", "Wishlist"),
    "/wishlist.html": ("/wishlist", "Wishlist"),
    "/wrapped": ("/wrapped", "Wrapped"),
    "/wrapped.html": ("/wrapped", "Wrapped"),
    "/tasks": ("/tasks", "Tasks"),
    "/tasks.html": ("/tasks", "Tasks"),
    "/danonsha": ("/danonsha", "danonsha"),
    "/danonsha.html": ("/danonsha", "danonsha"),
}

BOT_UA_RE = re.compile(
    r"(bot|spider|crawl|slurp|mediapartners|curl/|wget/|python-requests|httpx|aiohttp|"
    r"headlesschrome|lighthouse|uptimerobot|pingdom|statuscake|go-http-client|facebookexternalhit|"
    r"discordbot|telegrambot|twitterbot|whatsapp|yandexbot|googlebot|bingbot|applebot|semrush|ahrefs)",
    flags=re.IGNORECASE,
)

RU_SHORT_MONTHS = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")

_VOD_NAME_RE = re.compile(r"[\w. -]+", flags=re.UNICODE)


def _default_safe_name(value: str) -> bool:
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
    return _VOD_NAME_RE.fullmatch(value) is not None


class GeoIPClassifier(Protocol):
    """Узкий интерфейс взаимодействия сервиса аналитики с GeoIP-провайдером."""

    def classify_country(
        self,
        *,
        ip: str,
        trusted_proxy: bool,
        peer_host: str,
        headers: Mapping[str, str],
    ) -> str: ...

    def status(self) -> dict[str, Any]: ...


class VodTrafficRecorder(Protocol):
    """Узкий интерфейс регистрации байтов стриминга без связывания VOD с AnalyticsService."""

    def __call__(self, vod_id: str, byte_count: int) -> None: ...


class AdminAuditRecorder(Protocol):
    """Узкий интерфейс записи административных действий в журнал аудита."""

    def __call__(
        self,
        request: Any,
        action: str,
        status: str = "ok",
        detail: str = "",
    ) -> None: ...


def fmt_short_day_ru(ymd: str) -> str:
    parts = ymd.split("-")
    if len(parts) != 3:
        return ymd
    with contextlib.suppress(ValueError):
        m = max(1, min(12, int(parts[1])))
        d = int(parts[2])
        return f"{d} {RU_SHORT_MONTHS[m - 1]}"
    return ymd


def visitor_daily_hash(day: str, ip: str, ua: str, secret_key: str) -> str:
    salt = secret_key.encode("utf-8")
    msg = f"{day}|{ip}|{ua[:160]}".encode("utf-8", errors="replace")
    return hmac.new(salt, msg, hashlib.sha256).hexdigest()[:20]


def classify_user_agent(ua: str) -> tuple[str, str, str]:
    u = ua.lower()
    if any(k in u for k in ("ipad", "tablet", "playbook", "silk")):
        device = "Планшет"
    elif any(k in u for k in ("mobi", "iphone", "ipod", "android")):
        device = "Смартфон"
    else:
        device = "ПК"

    if "telegram" in u:
        browser = "Telegram"
    elif "yabrowser" in u or "yandex" in u:
        browser = "Яндекс"
    elif "edg/" in u or "edga/" in u or "edgios/" in u:
        browser = "Edge"
    elif "opr/" in u or "opera" in u:
        browser = "Opera"
    elif "firefox/" in u or "fxios/" in u:
        browser = "Firefox"
    elif "chrome/" in u or "crios/" in u:
        browser = "Chrome"
    elif "safari/" in u:
        browser = "Safari"
    else:
        browser = "Другой"

    if "windows" in u:
        os_name = "Windows"
    elif "android" in u:
        os_name = "Android"
    elif "iphone" in u or "ipad" in u or "cpu os" in u:
        os_name = "iOS"
    elif "mac os x" in u or "macintosh" in u:
        os_name = "macOS"
    elif "linux" in u:
        os_name = "Linux"
    else:
        os_name = "Другая"
    return device, browser, os_name


def classify_referrer(ref: str, self_host: str, public_origin: str = "") -> str:
    raw = (ref or "").strip()
    if not raw:
        return "Прямой заход"
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
    except Exception:
        return "Прямой заход"
    if not host:
        return "Прямой заход"
    clean_self = (self_host or "").split(":", 1)[0].lower()
    if host == clean_self or (public_origin and host == (urlsplit(public_origin).hostname or "").lower()):
        return ""
    if host.startswith("www."):
        host = host[4:]
    if host in ("t.me", "telegram.me", "telegram.org") or host.endswith(".t.me"):
        return "Telegram"
    if "twitch.tv" in host:
        return "Twitch"
    if "discord.com" in host or "discord.gg" in host:
        return "Discord"
    if "youtube.com" in host or host == "youtu.be":
        return "YouTube"
    if "yandex." in host or host == "ya.ru":
        return "Яндекс"
    if "google." in host:
        return "Google"
    if host in ("vk.com", "vk.ru"):
        return "VK"
    if "github.com" in host:
        return "GitHub"
    if "boosty.to" in host:
        return "Boosty"
    return host[:60]


class AnalyticsService:
    """Единый владелец буфера телеметрии, фонового сброса, агрегатов и аудита админа."""

    def __init__(
        self,
        repository: AnalyticsRepository,
        *,
        geoip: GeoIPClassifier | None = None,
        secret_key_provider: Callable[[], str] = lambda: "",
        client_ip_fn: Callable[[Any], str] | None = None,
        is_trusted_proxy_fn: Callable[[Any], bool] | None = None,
        effective_host_fn: Callable[[Any], str] | None = None,
        public_origin_provider: str | Callable[[], str] = "",
        safe_name_fn: Callable[[str], bool] = _default_safe_name,
        on_5xx_fn: Callable[[int, str], Any] | None = None,
        country_labels: Mapping[str, str] = COUNTRY_LABELS,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._repository = repository
        self._geoip = geoip
        self._secret_key_provider = secret_key_provider
        self._client_ip_fn = client_ip_fn
        self._is_trusted_proxy_fn = is_trusted_proxy_fn
        self._effective_host_fn = effective_host_fn
        self._public_origin_provider = public_origin_provider
        self._safe_name_fn = safe_name_fn
        self._on_5xx_fn = on_5xx_fn
        self._country_labels = country_labels
        self._now_fn = now_fn

        self.buf_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._flusher_lock = threading.Lock()
        self.flusher_started = False
        self.last_prune_ts = 0.0

        # Единые in-memory буферы агрегации до сброса в analytics.db
        self.buf_daily: dict[str, list[float | int]] = {}
        self.buf_hourly: dict[int, list[int]] = {}
        self.buf_visitors: dict[tuple[str, str], list[int]] = {}
        self.buf_hourly_visitors: set[tuple[int, str]] = set()
        self.buf_pages: dict[tuple[str, str], int] = {}
        self.buf_referrers: dict[tuple[str, str], int] = {}
        self.buf_artwork: dict[tuple[str, str], int] = {}
        self.buf_devices: dict[tuple[str, str, str], int] = {}
        self.buf_vods: dict[str, list[int]] = {}
        self.active_visitors: dict[str, tuple[float, str]] = {}
        self.recent_vod_events: dict[tuple[str, str, str], float] = {}

    def _public_origin(self) -> str:
        val = self._public_origin_provider() if callable(self._public_origin_provider) else self._public_origin_provider
        return str(val or "")

    def _client_ip(self, request: Any) -> str:
        if self._client_ip_fn is not None:
            return self._client_ip_fn(request)
        client = getattr(request, "client", None)
        return client.host if client else "unknown"

    def init_storage(self) -> None:
        self._repository.init_schema()

    def record_artwork(self, **counts: int) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(self._now_fn()))
        with self.buf_lock:
            for metric, count in counts.items():
                key = (day, metric)
                self.buf_artwork[key] = self.buf_artwork.get(key, 0) + count

    def record_vod_stream_bytes(self, vod_id: str, byte_count: int) -> None:
        if byte_count <= 0 or not vod_id:
            return
        now = self._now_fn()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        hbucket = int(now // 3600)
        with self.buf_lock:
            d = self.buf_daily.setdefault(day, [0] * (13 + len(_MUSIC_COUNTERS)))
            d[5] += byte_count
            hb = self.buf_hourly.setdefault(hbucket, [0, 0, 0, 0])
            hb[3] += byte_count
            if len(self.buf_vods) < 1024 or vod_id in self.buf_vods:
                vb = self.buf_vods.setdefault(vod_id, [0, 0, 0, 0, 0])
                vb[3] += byte_count

    def record_request_telemetry(
        self,
        request: Any,
        status_code: int,
        latency_ms: float,
        resp_bytes: int,
    ) -> None:
        path = request.url.path or "/"
        if path.startswith("/api/admin"):
            return
        if status_code >= 500 and self._on_5xx_fn is not None:
            self._on_5xx_fn(status_code, path)

        now = self._now_fn()
        now_i = int(now)
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        hbucket = int(now // 3600)
        ua = (request.headers.get("user-agent") or "")[:300]
        ip = self._client_ip(request)
        is_bot = bool(BOT_UA_RE.search(ua)) if ua else False
        purpose = (
            request.headers.get("sec-purpose")
            or request.headers.get("purpose")
            or request.headers.get("x-moz")
            or ""
        ).lower()
        is_prefetch = "prefetch" in purpose or "prerender" in purpose

        is_api = path.startswith("/api/")
        canonical_page = ""
        if request.method == "GET" and status_code == 200 and not is_api:
            norm_p = path.rstrip("/") or "/"
            tracked = TRACKED_PAGES.get(norm_p)
            if tracked:
                canonical_page = tracked[0]

        vod_event_id = ""
        vod_event_kind = ""  # "play" | "download" | "chat"
        if path.startswith("/api/vods/") and status_code in (200, 206):
            rest = path[len("/api/vods/") :]
            if rest.endswith("/stream") and request.method == "GET":
                raw_vid = rest[: -len("/stream")].strip("/")
                if self._safe_name_fn(raw_vid):
                    vod_event_id = raw_vid
                    want_dl = (request.query_params.get("download") or "").strip() == "1"
                    rng = (request.headers.get("range") or "").strip().lower()
                    is_initial_range = (not rng) or rng.startswith("bytes=0-")
                    if want_dl and is_initial_range:
                        vod_event_kind = "download"
                    elif not want_dl and rng != "bytes=0-191":
                        vod_event_kind = "play"
            elif rest.endswith("/chat") and request.method == "GET" and status_code == 200:
                raw_vid = rest[: -len("/chat")].strip("/")
                if self._safe_name_fn(raw_vid):
                    vod_event_id = raw_vid
                    vod_event_kind = "chat"
        elif path.startswith("/vods/") and request.method == "GET" and status_code in (200, 206):
            parts = [p for p in path.split("/") if p]
            if (
                len(parts) == 3
                and parts[2].lower().endswith((".mp4", ".webm", ".mkv", ".mov"))
                and self._safe_name_fn(parts[1])
            ):
                rng = (request.headers.get("range") or "").strip().lower()
                if rng != "bytes=0-191":
                    vod_event_id = parts[1]
                    vod_event_kind = "play"

        vhash = ""
        if not is_bot:
            vhash = visitor_daily_hash(day, ip, ua, str(self._secret_key_provider() or ""))

        # Классификация страны до захвата буферного лока (внешних HTTP-запросов не делает)
        cc = ""
        dev = ""
        brw = ""
        os_name = ""
        ref_src = ""
        should_record_page = bool(not is_bot and canonical_page and not is_prefetch)
        if should_record_page:
            self_host = (
                self._effective_host_fn(request)
                if self._effective_host_fn is not None
                else (request.headers.get("host") or "")
            )
            ref_src = classify_referrer(
                request.headers.get("referer") or "",
                self_host,
                self._public_origin(),
            )
            dev, brw, os_name = classify_user_agent(ua)
            if self._geoip is not None:
                trusted_proxy = (
                    self._is_trusted_proxy_fn(request) if self._is_trusted_proxy_fn is not None else False
                )
                peer_host = request.client.host if request.client else ""
                cc = self._geoip.classify_country(
                    ip=ip,
                    trusted_proxy=trusted_proxy,
                    peer_host=peer_host,
                    headers=request.headers,
                )
            else:
                cc = "DIRECT"

        with self.buf_lock:
            d = self.buf_daily.setdefault(day, [0] * (13 + len(_MUSIC_COUNTERS)))
            hb = self.buf_hourly.setdefault(hbucket, [0, 0, 0, 0])

            d[5] += max(0, resp_bytes)
            hb[3] += max(0, resp_bytes)
            d[11] += max(0.0, latency_ms)
            d[12] += 1

            if 200 <= status_code < 300:
                d[6] += 1
            elif 300 <= status_code < 400:
                d[7] += 1
            elif 400 <= status_code < 500:
                d[8] += 1
                if status_code in (401, 403, 413, 429):
                    d[10] += 1
            elif status_code >= 500:
                d[_error_counter(path)] += 1

            if is_bot:
                d[2] += 1
                return

            if is_api:
                d[1] += 1
                hb[1] += 1

            if should_record_page:
                d[0] += 1
                hb[0] += 1
                if len(self.buf_pages) < 512:
                    self.buf_pages[(day, canonical_page)] = self.buf_pages.get((day, canonical_page), 0) + 1

                if vhash:
                    if len(self.buf_visitors) < 8192:
                        vis = self.buf_visitors.get((day, vhash))
                        if vis is None:
                            self.buf_visitors[(day, vhash)] = [now_i, now_i, 1]
                        else:
                            vis[1] = now_i
                            vis[2] += 1
                    if len(self.buf_hourly_visitors) < 8192:
                        self.buf_hourly_visitors.add((hbucket, vhash))

                    if len(self.active_visitors) > 2048:
                        cutoff_act = now - 300.0
                        stale_v = [k for k, v in self.active_visitors.items() if v[0] < cutoff_act]
                        for k in stale_v:
                            self.active_visitors.pop(k, None)
                    if len(self.active_visitors) < 2048:
                        self.active_visitors[vhash] = (now, canonical_page)

                if ref_src and len(self.buf_referrers) < 1024:
                    self.buf_referrers[(day, ref_src)] = self.buf_referrers.get((day, ref_src), 0) + 1

                if len(self.buf_devices) < 1024:
                    for kind, val in (("device", dev), ("browser", brw), ("os", os_name), ("country", cc)):
                        self.buf_devices[(day, kind, val)] = self.buf_devices.get((day, kind, val), 0) + 1

            if vod_event_id and vod_event_kind and vhash:
                if len(self.recent_vod_events) > 4096:
                    cutoff_vod = now - 900.0
                    stale_vod = [k for k, ts_v in self.recent_vod_events.items() if ts_v < cutoff_vod]
                    for k in stale_vod:
                        self.recent_vod_events.pop(k, None)
                dedup_key = (vhash, vod_event_id, vod_event_kind)
                prev_ts = self.recent_vod_events.get(dedup_key, 0.0)
                if now - prev_ts >= 900.0:
                    self.recent_vod_events[dedup_key] = now
                    if len(self.buf_vods) < 1024 or vod_event_id in self.buf_vods:
                        vb = self.buf_vods.setdefault(vod_event_id, [0, 0, 0, 0, 0])
                        if vod_event_kind == "play":
                            d[3] += 1
                            hb[2] += 1
                            vb[0] += 1
                            vb[4] = now_i
                        elif vod_event_kind == "download":
                            d[4] += 1
                            vb[1] += 1
                            vb[4] = now_i
                        elif vod_event_kind == "chat":
                            vb[2] += 1

    def _merge_snapshot_back_locked(
        self,
        *,
        snap_daily: dict[str, list[float | int]],
        snap_hourly: dict[int, list[int]],
        snap_visitors: dict[tuple[str, str], list[int]],
        snap_hvisitors: list[tuple[int, str]],
        snap_pages: dict[tuple[str, str], int],
        snap_refs: dict[tuple[str, str], int],
        snap_devs: dict[tuple[str, str, str], int],
        snap_vods: dict[str, list[int]],
    ) -> None:
        """Возвращает несохранённый снимок обратно в буфер при сбое SQLite."""
        for day, vals in snap_daily.items():
            cur = self.buf_daily.get(day)
            if cur is None:
                self.buf_daily[day] = list(vals)
            else:
                for idx in range(len(cur)):
                    cur[idx] += vals[idx]

        for hb, hvals in snap_hourly.items():
            cur_hb = self.buf_hourly.get(hb)
            if cur_hb is None:
                self.buf_hourly[hb] = list(hvals)
            else:
                for idx in range(len(cur_hb)):
                    cur_hb[idx] += hvals[idx]

        for key, vvals in snap_visitors.items():
            cur_v = self.buf_visitors.get(key)
            if cur_v is None:
                self.buf_visitors[key] = list(vvals)
            else:
                cur_v[0] = min(cur_v[0], vvals[0])
                cur_v[1] = max(cur_v[1], vvals[1])
                cur_v[2] += vvals[2]

        self.buf_hourly_visitors.update(snap_hvisitors)

        for key, cnt in snap_pages.items():
            self.buf_pages[key] = self.buf_pages.get(key, 0) + cnt
        for key, cnt in snap_refs.items():
            self.buf_referrers[key] = self.buf_referrers.get(key, 0) + cnt
        for key, cnt in snap_devs.items():
            self.buf_devices[key] = self.buf_devices.get(key, 0) + cnt

        for vod_id, vvals in snap_vods.items():
            cur_vod = self.buf_vods.get(vod_id)
            if cur_vod is None:
                self.buf_vods[vod_id] = list(vvals)
            else:
                for idx in range(4):
                    cur_vod[idx] += vvals[idx]
                cur_vod[4] = max(cur_vod[4], vvals[4])

    def flush_buffer(self) -> bool:
        """Сбрасывает накопленный буфер в analytics.db без потери событий при конкурентности и ошибках."""
        with self._flush_lock:
            with self.buf_lock:
                if (
                    not self.buf_daily
                    and not self.buf_hourly
                    and not self.buf_visitors
                    and not self.buf_hourly_visitors
                    and not self.buf_pages
                    and not self.buf_referrers
                    and not self.buf_devices
                    and not self.buf_artwork
                    and not self.buf_vods
                ):
                    return True
                snap_daily = {k: list(v) for k, v in self.buf_daily.items()}
                self.buf_daily.clear()
                snap_hourly = {k: list(v) for k, v in self.buf_hourly.items()}
                self.buf_hourly.clear()
                snap_visitors = {k: list(v) for k, v in self.buf_visitors.items()}
                self.buf_visitors.clear()
                snap_hvisitors = list(self.buf_hourly_visitors)
                self.buf_hourly_visitors.clear()
                snap_pages = dict(self.buf_pages)
                self.buf_pages.clear()
                snap_refs = dict(self.buf_referrers)
                self.buf_referrers.clear()
                snap_artwork, self.buf_artwork = self.buf_artwork, {}
                snap_devs = dict(self.buf_devices)
                self.buf_devices.clear()
                snap_vods = {k: list(v) for k, v in self.buf_vods.items()}
                self.buf_vods.clear()

            now = self._now_fn()
            prev_prune_ts = self.last_prune_ts
            prune_hourly_before: int | None = None
            prune_hourly_visitors_before: int | None = None
            prune_daily_visitors_before: str | None = None
            should_prune = (now - self.last_prune_ts) > 3600.0
            if should_prune:
                self.last_prune_ts = now
                cur_hb = int(now // 3600)
                prune_hourly_before = cur_hb - 24 * 14
                prune_hourly_visitors_before = cur_hb - 72
                prune_daily_visitors_before = time.strftime("%Y-%m-%d", time.localtime(now - 90 * 86400))

            try:
                self._repository.flush_aggregates(
                    daily=snap_daily,
                    hourly=snap_hourly,
                    visitors=snap_visitors,
                    hourly_visitors=snap_hvisitors,
                    pages=snap_pages,
                    referrers=snap_refs,
                    devices=snap_devs,
                    artwork=snap_artwork,
                    vods=snap_vods,
                    prune_hourly_before=prune_hourly_before,
                    prune_hourly_visitors_before=prune_hourly_visitors_before,
                    prune_daily_visitors_before=prune_daily_visitors_before,
                )
                return True
            except Exception:
                self.last_prune_ts = prev_prune_ts
                with self.buf_lock:
                    for key, count in snap_artwork.items():
                        self.buf_artwork[key] = self.buf_artwork.get(key, 0) + count
                    self._merge_snapshot_back_locked(
                        snap_daily=snap_daily,
                        snap_hourly=snap_hourly,
                        snap_visitors=snap_visitors,
                        snap_hvisitors=snap_hvisitors,
                        snap_pages=snap_pages,
                        snap_refs=snap_refs,
                        snap_devs=snap_devs,
                        snap_vods=snap_vods,
                    )
                return False

    def start_flusher(self, interval_s: float = 4.0) -> None:
        with self._flusher_lock:
            if self.flusher_started:
                return
            self.flusher_started = True

        def _worker() -> None:
            while True:
                time.sleep(interval_s)
                with contextlib.suppress(Exception):
                    self.flush_buffer()

        threading.Thread(target=_worker, name="krafen-analytics-flusher", daemon=True).start()

    def clear_analytics(self) -> None:
        """Сбрасывает буферы и очищает данные аналитики в `analytics.db`."""
        with self._flush_lock:
            with self.buf_lock:
                self.buf_daily.clear()
                self.buf_hourly.clear()
                self.buf_visitors.clear()
                self.buf_hourly_visitors.clear()
                self.buf_pages.clear()
                self.buf_referrers.clear()
                self.buf_devices.clear()
                self.buf_artwork.clear()
                self.buf_vods.clear()
                self.active_visitors.clear()
                self.recent_vod_events.clear()
            self._repository.clear_analytics_tables()

    def log_admin_event(
        self,
        request: Any,
        action: str,
        status: str = "ok",
        detail: str = "",
    ) -> None:
        ip = self._client_ip(request) if request is not None else "system"
        now_i = int(self._now_fn())
        clean_act = text(action, 60)
        clean_st = text(status, 24)
        clean_det = text(detail, 260)
        with contextlib.suppress(Exception):
            self._repository.record_admin_audit(
                ts=now_i,
                action=clean_act,
                status=clean_st,
                ip=ip[:80],
                detail=clean_det,
                keep_last=500,
            )

    def get_audit_log(self, *, limit: int = 60) -> list[dict[str, Any]]:
        return self._repository.read_audit_log(limit=limit)

    def get_realtime_snapshot(self, *, now: float | None = None) -> tuple[int, dict[str, int]]:
        cur_now = self._now_fn() if now is None else now
        active_cutoff = cur_now - 300.0
        active_by_page: dict[str, int] = {}
        with self.buf_lock:
            stale_keys = [k for k, v in self.active_visitors.items() if v[0] < active_cutoff]
            for k in stale_keys:
                self.active_visitors.pop(k, None)
            online_now = len(self.active_visitors)
            for _, pg in self.active_visitors.values():
                active_by_page[pg] = active_by_page.get(pg, 0) + 1
        return online_now, active_by_page

    def get_analytics_summary(
        self,
        *,
        span_days: int = 14,
        server_started_at: float = 0.0,
        flush: bool = True,
    ) -> dict[str, Any]:
        """Собирает срез трафика, графики, разбивки, VOD-статистику, GeoIP-статус и аудит."""
        span = max(7, min(90, int(span_days or 14)))
        if flush:
            with contextlib.suppress(Exception):
                self.flush_buffer()

        now = self._now_fn()
        today_ymd = time.strftime("%Y-%m-%d", time.localtime(now))
        start_ymd = time.strftime("%Y-%m-%d", time.localtime(now - (span - 1) * 86400))
        cur_hbucket = int(now // 3600)
        start_hbucket = cur_hbucket - 23

        online_now, active_by_page = self.get_realtime_snapshot(now=now)
        aggs = self._repository.read_overview_aggregates(
            today_ymd=today_ymd,
            start_ymd=start_ymd,
            start_hbucket=start_hbucket,
        )

        today_row = aggs["today_row"]
        period_sum = aggs["period_sum"]
        all_sum = aggs["all_sum"]
        daily_map = aggs["daily_map"]
        daily_uniq_map = aggs["daily_uniq_map"]
        hourly_map = aggs["hourly_map"]
        hourly_uniq_map = aggs["hourly_uniq_map"]
        page_rows = aggs["page_rows"]
        ref_rows = aggs["ref_rows"]
        dev_rows = aggs["dev_rows"]
        artwork = dict(aggs.get("artwork", {}))
        # Older rows counted 451 both separately and as an error. Correct only that overlap.
        legacy_451 = artwork.get("yandex_451", 0)
        if legacy_451:
            artwork["yandex_errors"] = max(0, artwork.get("yandex_errors", 0) - legacy_451)
        if "yandex_restricted" in artwork:
            artwork["yandex_451"] = legacy_451 + artwork.pop("yandex_restricted")

        hourly_24h: list[dict[str, Any]] = []
        for hb in range(start_hbucket, cur_hbucket + 1):
            hr = hourly_map.get(hb, {})
            ts_h = hb * 3600
            hourly_24h.append(
                {
                    "ts": ts_h,
                    "label": time.strftime("%H:00", time.localtime(ts_h)),
                    "views": int(hr.get("views") or 0),
                    "uniques": int(hourly_uniq_map.get(hb, 0)),
                    "vod_plays": int(hr.get("vod_plays") or 0),
                    "api_hits": int(hr.get("api_hits") or 0),
                }
            )

        daily_series: list[dict[str, Any]] = []
        for offset in range(span - 1, -1, -1):
            d_ts = now - offset * 86400
            ymd = time.strftime("%Y-%m-%d", time.localtime(d_ts))
            dr = daily_map.get(ymd, {})
            daily_series.append(
                {
                    "date": ymd,
                    "label": fmt_short_day_ru(ymd),
                    "views": int(dr.get("views") or 0),
                    "uniques": int(daily_uniq_map.get(ymd, 0)),
                    "vod_plays": int(dr.get("vod_plays") or 0),
                    "bytes_sent": int(dr.get("bytes_sent") or 0),
                }
            )

        page_labels = {v[0]: v[1] for v in TRACKED_PAGES.values()}
        total_pg_views = sum(int(r["v"] or 0) for r in page_rows) or 1
        pages_breakdown = [
            {
                "path": r["page"],
                "label": page_labels.get(r["page"], r["page"]),
                "views": int(r["v"] or 0),
                "pct": round(int(r["v"] or 0) * 100.0 / total_pg_views, 1),
            }
            for r in page_rows
        ]

        total_refs = sum(int(r["v"] or 0) for r in ref_rows) or 1
        referrers_breakdown = [
            {
                "source": r["source"],
                "views": int(r["v"] or 0),
                "pct": round(int(r["v"] or 0) * 100.0 / total_refs, 1),
            }
            for r in ref_rows
        ]

        grouped_devs: dict[str, list[dict[str, Any]]] = {"device": [], "browser": [], "os": [], "country": []}
        kind_totals: dict[str, int] = {"device": 0, "browser": 0, "os": 0, "country": 0}
        for r in dev_rows:
            k = r["kind"]
            if k in kind_totals:
                kind_totals[k] += int(r["v"] or 0)
        for r in dev_rows:
            k = r["kind"]
            if k not in grouped_devs or len(grouped_devs[k]) >= 8:
                continue
            v = int(r["v"] or 0)
            raw_name = str(r["name"] or "")
            if k == "country":
                if raw_name == "LOCAL":
                    label = "Локальная сеть"
                elif raw_name == "DIRECT":
                    label = "Прямое подключение"
                else:
                    label = self._country_labels.get(raw_name, raw_name)
            else:
                label = raw_name
            grouped_devs[k].append(
                {
                    "code": raw_name,
                    "label": label,
                    "views": v,
                    "pct": round(v * 100.0 / max(1, kind_totals[k]), 1),
                }
            )

        req_cnt_period = int(period_sum.get("req_cnt") or 0)
        avg_lat_ms = round(float(period_sum.get("lat_sum") or 0.0) / req_cnt_period, 1) if req_cnt_period > 0 else 0.0
        today_req_cnt = int(today_row.get("req_count") or 0) if today_row else 0
        today_lat_ms = (
            round(float(today_row.get("latency_sum_ms") or 0.0) / today_req_cnt, 1)
            if (today_row and today_req_cnt > 0)
            else 0.0
        )

        return {
            "span_days": span,
            "realtime": {
                "online_now": online_now,
                "active_pages": active_by_page,
                "server_time": int(now),
                "uptime_s": max(0, int(now - server_started_at)),
            },
            "kpis": {
                "today": {
                    "views": int(today_row.get("views") or 0) if today_row else 0,
                    "uniques": aggs["today_uniques"],
                    "vod_plays": int(today_row.get("vod_plays") or 0) if today_row else 0,
                    "vod_downloads": int(today_row.get("vod_downloads") or 0) if today_row else 0,
                    "api_hits": int(today_row.get("api_hits") or 0) if today_row else 0,
                    "bot_hits": int(today_row.get("bot_hits") or 0) if today_row else 0,
                    "blocked_hits": int(today_row.get("blocked_hits") or 0) if today_row else 0,
                    "bytes_sent": int(today_row.get("bytes_sent") or 0) if today_row else 0,
                    "avg_latency_ms": today_lat_ms,
                },
                "period": {
                    "views": int(period_sum.get("views") or 0),
                    "uniques": aggs["period_uniques"],
                    "vod_plays": int(period_sum.get("vod_plays") or 0),
                    "vod_downloads": int(period_sum.get("vod_downloads") or 0),
                    "api_hits": int(period_sum.get("api_hits") or 0),
                    "bot_hits": int(period_sum.get("bot_hits") or 0),
                    "blocked_hits": int(period_sum.get("blocked_hits") or 0),
                    "bytes_sent": int(period_sum.get("bytes_sent") or 0),
                    "avg_latency_ms": avg_lat_ms,
                    "status_2xx": int(period_sum.get("s2xx") or 0),
                    "status_3xx": int(period_sum.get("s3xx") or 0),
                    "status_4xx": int(period_sum.get("s4xx") or 0),
                    "status_5xx": int(period_sum.get("s5xx") or 0),
                    "legacy_5xx": int(period_sum.get("legacy_5xx") or 0),
                    "artwork": artwork,
                    "music_5xx": {
                        name: int(period_sum.get(f"{name}_5xx") or 0) for name in _MUSIC_COUNTERS
                    },
                },
                "all_time": {
                    "views": int(all_sum.get("views") or 0),
                    "uniques": aggs["all_uniques"],
                    "vod_plays": int(all_sum.get("vod_plays") or 0),
                    "vod_downloads": int(all_sum.get("vod_downloads") or 0),
                    "api_hits": int(all_sum.get("api_hits") or 0),
                    "bot_hits": int(all_sum.get("bot_hits") or 0),
                    "blocked_hits": int(all_sum.get("blocked_hits") or 0),
                    "bytes_sent": int(all_sum.get("bytes_sent") or 0),
                },
            },
            "charts": {
                "hourly_24h": hourly_24h,
                "daily": daily_series,
            },
            "breakdowns": {
                "pages": pages_breakdown,
                "referrers": referrers_breakdown,
                "devices": grouped_devs["device"],
                "browsers": grouped_devs["browser"],
                "os": grouped_devs["os"],
                "countries": grouped_devs["country"],
            },
            "vod_stat_map": aggs["vod_stat_map"],
            "audit_log": aggs["audit_rows"],
            "geo": self._geoip.status() if self._geoip is not None else {},
        }
