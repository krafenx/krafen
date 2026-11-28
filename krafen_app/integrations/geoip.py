"""Интеграция GeoIP: IPinfo Lite (MMDB), резервный geoip2fast, кэширование и нормализация."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from krafen_app.config import IPINFO_CHECK_SEC, IPINFO_MAX_AGE_SEC, IPINFO_URL_TEMPLATE

try:  # необязательная зависимость: без неё используется только резерв geoip2fast
    import maxminddb as _default_maxminddb
except ImportError:  # pragma: no cover
    _default_maxminddb = None

try:  # необязательная зависимость: без неё страна определяется только через Cloudflare / IPinfo
    from geoip2fast import GeoIP2Fast as _default_geoip2fast
except ImportError:  # pragma: no cover
    _default_geoip2fast = None


COUNTRY_LABELS: dict[str, str] = {
    "RU": "Россия",
    "BY": "Беларусь",
    "KZ": "Казахстан",
    "UA": "Украина",
    "DE": "Германия",
    "NL": "Нидерланды",
    "FI": "Финляндия",
    "US": "США",
    "GB": "Великобритания",
    "PL": "Польша",
    "FR": "Франция",
    "TR": "Турция",
    "AM": "Армения",
    "GE": "Грузия",
    "UZ": "Узбекистан",
    "EE": "Эстония",
    "LV": "Латвия",
    "LT": "Литва",
    "SE": "Швеция",
}

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(r"\b(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}\b")


def is_valid_country_code(code: str) -> bool:
    cc = (code or "").strip().upper()
    return len(cc) == 2 and cc.isalpha() and cc != "XX"


@dataclass(frozen=True)
class GeoIPLookupResult:
    """Нормализованный результат локального определения географии без утечки IP."""

    country_code: str
    region: str = ""
    source: str = "unresolved"


def normalize_ipinfo_record(rec: Any) -> GeoIPLookupResult | None:
    """Нормализует ответ IPinfo Lite (country_code + region/continent при наличии)."""
    if not isinstance(rec, dict):
        return None
    cc = str(rec.get("country_code") or rec.get("country") or "").strip().upper()
    if not is_valid_country_code(cc):
        return None
    region = str(
        rec.get("region")
        or rec.get("region_name")
        or rec.get("continent")
        or rec.get("continent_code")
        or ""
    ).strip()[:64]
    return GeoIPLookupResult(country_code=cc, region=region, source="ipinfo")


def normalize_geoip2fast_record(rec: Any) -> GeoIPLookupResult | None:
    """Нормализует ответ встроенной базы geoip2fast."""
    if rec is None:
        return None
    cc = str(getattr(rec, "country_code", "") or "").strip().upper()
    if not is_valid_country_code(cc):
        return None
    region = str(getattr(rec, "country_name", "") or "").strip()[:64]
    return GeoIPLookupResult(country_code=cc, region=region, source="geoip2fast")


class GeoIPService:
    """Управляет локальными провайдерами GeoIP (IPinfo Lite MMDB + geoip2fast) и статистикой."""

    def __init__(
        self,
        *,
        ipinfo_db_path_provider: Path | Callable[[], Path],
        ipinfo_token_provider: str | Callable[[], str] = "",
        url_template: str = IPINFO_URL_TEMPLATE,
        max_age_sec: float = IPINFO_MAX_AGE_SEC,
        check_sec: float = IPINFO_CHECK_SEC,
        maxminddb_module: Any = _default_maxminddb,
        geoip2fast_cls: Any = _default_geoip2fast,
        http_get: Callable[..., Any] = requests.get,
        log_fn: Callable[[str], None] | None = None,
        now_fn: Callable[[], float] = time.time,
        cache_max_entries: int = 4096,
        cache_ttl_sec: float = 1800.0,
    ) -> None:
        self._db_path_provider = ipinfo_db_path_provider
        self._token_provider = ipinfo_token_provider
        self._url_template = url_template
        self._max_age_sec = float(max_age_sec)
        self._check_sec = float(check_sec)
        self.maxminddb_module = maxminddb_module
        self.geoip2fast_cls = geoip2fast_cls
        self._http_get = http_get
        self._log_fn = log_fn
        self._now_fn = now_fn
        self._cache_max_entries = max(16, int(cache_max_entries))
        self._cache_ttl_sec = max(1.0, float(cache_ttl_sec))

        self._ipinfo_reader: Any = None
        self._ipinfo_reader_mtime = 0.0
        self._ipinfo_lock = threading.Lock()
        self._updater_lock = threading.Lock()
        self._updater_started = False

        self._geoip_db: Any = None
        self._geoip_lock = threading.Lock()

        self._stats_lock = threading.Lock()
        self.source_counts: dict[str, int] = {}
        self.ipinfo_last: dict[str, Any] = {"attempt_ts": 0.0, "ok": None, "error": ""}
        # Диагностика источников IP посетителя (сами IP-адреса не сохраняются и не логируются)
        self.conn_counts: dict[str, int] = {
            "total": 0,
            "trusted_peer": 0,
            "public_untrusted_peer": 0,
            "private_untrusted_peer": 0,
            "hdr_x_real_ip": 0,
            "hdr_x_forwarded_for": 0,
            "hdr_cf_connecting_ip": 0,
            "hdr_cf_ipcountry": 0,
        }

        self._cache_lock = threading.Lock()
        self._lookup_cache: OrderedDict[str, tuple[float, GeoIPLookupResult]] = OrderedDict()

    def _db_path(self) -> Path:
        return self._db_path_provider() if callable(self._db_path_provider) else self._db_path_provider

    def _token(self) -> str:
        val = self._token_provider() if callable(self._token_provider) else self._token_provider
        return str(val or "")

    def mask_message(self, message: str) -> str:
        """Удаляет токен IPinfo и потенциальные IPv4/IPv6-адреса из диагностических сообщений."""
        out = str(message or "")
        token = self._token()
        if token:
            out = out.replace(token, "***")
        out = _IPV4_RE.sub("[ip]", out)
        out = _IPV6_RE.sub("[ip]", out)
        return out

    def log(self, message: str) -> None:
        cleaned = f"[geo] {self.mask_message(message)}"
        if self._log_fn is not None:
            self._log_fn(cleaned)
        else:
            print(cleaned, flush=True)

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._lookup_cache.clear()

    def _count_source(self, source: str) -> None:
        with self._stats_lock:
            self.source_counts[source] = self.source_counts.get(source, 0) + 1

    def note_connection(
        self,
        *,
        trusted_proxy: bool,
        peer_host: str,
        headers: Mapping[str, str],
    ) -> None:
        try:
            addr = ipaddress.ip_address(peer_host)
            peer_public = not addr.is_private and not addr.is_loopback
        except ValueError:
            peer_public = False
        with self._stats_lock:
            c = self.conn_counts
            c["total"] += 1
            if trusted_proxy:
                c["trusted_peer"] += 1
            elif peer_public:
                c["public_untrusted_peer"] += 1
            else:
                c["private_untrusted_peer"] += 1
            for key, header in (
                ("hdr_x_real_ip", "x-real-ip"),
                ("hdr_x_forwarded_for", "x-forwarded-for"),
                ("hdr_cf_connecting_ip", "cf-connecting-ip"),
                ("hdr_cf_ipcountry", "cf-ipcountry"),
            ):
                if headers.get(header):
                    c[key] += 1

    def status(self) -> dict[str, Any]:
        """Состояние географии для админки. Токен и IP посетителей не возвращаются."""
        db_path = self._db_path()
        try:
            st = db_path.stat()
            db_exists, db_bytes, db_mtime = True, st.st_size, int(st.st_mtime)
        except OSError:
            db_exists, db_bytes, db_mtime = False, 0, 0
        with self._stats_lock:
            counts = dict(self.source_counts)
            conn = dict(self.conn_counts)
            last_attempt = int(self.ipinfo_last["attempt_ts"] or 0)
            last_ok = self.ipinfo_last["ok"]
            last_err = self.ipinfo_last["error"]
        return {
            "maxminddb_installed": self.maxminddb_module is not None,
            "geoip2fast_installed": self.geoip2fast_cls is not None,
            "ipinfo_token_set": bool(self._token()),
            "ipinfo_db_exists": db_exists,
            "ipinfo_db_bytes": db_bytes,
            "ipinfo_db_updated_ts": db_mtime,
            "ipinfo_last_attempt_ts": last_attempt,
            "ipinfo_last_ok": last_ok,
            "ipinfo_last_error": last_err,
            "sources": counts,
            "connections": conn,
        }

    def startup_warnings(self) -> None:
        if self.maxminddb_module is None:
            self.log("не установлен maxminddb: выполните pip install -r requirements.txt")
        if self.geoip2fast_cls is None:
            self.log("не установлен geoip2fast: выполните pip install -r requirements.txt")
        if not self._token():
            self.log("IPINFO_TOKEN не задан: база IPinfo Lite не загружается, используется резерв")

    def get_reader(self) -> Any:
        if self.maxminddb_module is None:
            return None
        db_path = self._db_path()
        try:
            mtime = db_path.stat().st_mtime
        except OSError:
            return None
        if self._ipinfo_reader is not None and mtime == self._ipinfo_reader_mtime:
            return self._ipinfo_reader
        with self._ipinfo_lock:
            if self._ipinfo_reader is not None and mtime == self._ipinfo_reader_mtime:
                return self._ipinfo_reader
            old_reader = self._ipinfo_reader
            try:
                new_reader = self.maxminddb_module.open_database(str(db_path))
                self._ipinfo_reader = new_reader
                self._ipinfo_reader_mtime = mtime
                self.clear_cache()
                if old_reader is not None:
                    with contextlib.suppress(Exception):
                        old_reader.close()
            except Exception as exc:
                self.log(f"не удалось открыть {db_path.name}: {type(exc).__name__}")
        return self._ipinfo_reader

    def _record_ipinfo_fail(self, message: str) -> None:
        masked = self.mask_message(message)[:200]
        with self._stats_lock:
            self.ipinfo_last["ok"] = False
            self.ipinfo_last["error"] = masked
        self.log(f"IPinfo Lite: ошибка загрузки ({masked})")

    def download_once(self) -> bool:
        """Скачивает ipinfo_lite.mmdb по токену (302 → CDN) и атомарно заменяет файл."""
        token = self._token()
        if not token or self.maxminddb_module is None:
            return False
        db_path = self._db_path()
        tmp = db_path.with_name(db_path.name + ".part")
        url = self._url_template.format(token=quote(token, safe=""))
        with self._stats_lock:
            self.ipinfo_last["attempt_ts"] = self._now_fn()
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._http_get(
                url,
                stream=True,
                timeout=(10, 180),
                headers={"User-Agent": "krafen-geo/1.0"},
            ) as resp:
                if resp.status_code != 200:
                    self._record_ipinfo_fail(f"HTTP {resp.status_code} (проверьте IPINFO_TOKEN)")
                    return False
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        if chunk:
                            fh.write(chunk)
            check = self.maxminddb_module.open_database(str(tmp))
            try:
                if not check.get("8.8.8.8"):
                    raise ValueError("база пустая или повреждена")
            finally:
                check.close()
            os.replace(tmp, db_path)
            self.clear_cache()
            with self._stats_lock:
                self.ipinfo_last["ok"] = True
                self.ipinfo_last["error"] = ""
            self.log("IPinfo Lite: база обновлена")
            return True
        except Exception as exc:
            self._record_ipinfo_fail(f"{type(exc).__name__}: {str(exc)[:160]}")
            with contextlib.suppress(OSError):
                tmp.unlink()
            return False

    def needs_update(self) -> bool:
        try:
            return self._now_fn() - self._db_path().stat().st_mtime >= self._max_age_sec
        except OSError:
            return True

    def start_updater(self) -> None:
        if not self._token():
            return
        with self._updater_lock:
            if self._updater_started:
                return
            self._updater_started = True

        def _worker() -> None:
            while True:
                if self.needs_update():
                    self.download_once()
                time.sleep(self._check_sec)

        threading.Thread(target=_worker, name="krafen-ipinfo-updater", daemon=True).start()

    def _lookup_uncached(self, ip: str) -> GeoIPLookupResult:
        reader = self.get_reader()
        if reader is not None:
            try:
                norm = normalize_ipinfo_record(reader.get(ip))
                if norm is not None:
                    return norm
            except Exception:
                pass

        if self.geoip2fast_cls is not None:
            if self._geoip_db is None:
                with self._geoip_lock:
                    if self._geoip_db is None:
                        try:
                            self._geoip_db = self.geoip2fast_cls()
                        except Exception:
                            self._geoip_db = False
            if self._geoip_db:
                try:
                    norm = normalize_geoip2fast_record(self._geoip_db.lookup(ip))
                    if norm is not None:
                        return norm
                except Exception:
                    pass

        return GeoIPLookupResult(country_code="", region="", source="unresolved")

    def lookup_ip_db(self, ip: str, *, record_stats: bool = True) -> GeoIPLookupResult:
        """Локальный поиск географии по IP с кэшем (без сетевых HTTP-запросов)."""
        clean_ip = str(ip or "").strip()
        if not clean_ip:
            if record_stats:
                self._count_source("unresolved")
            return GeoIPLookupResult(country_code="", region="", source="unresolved")

        now = self._now_fn()
        cached_res: GeoIPLookupResult | None = None
        with self._cache_lock:
            entry = self._lookup_cache.get(clean_ip)
            if entry is not None:
                exp_ts, res_val = entry
                if exp_ts > now:
                    self._lookup_cache.move_to_end(clean_ip)
                    cached_res = res_val
                else:
                    self._lookup_cache.pop(clean_ip, None)

        if cached_res is not None:
            if record_stats and cached_res.country_code:
                self._count_source(cached_res.source)
            return cached_res

        res = self._lookup_uncached(clean_ip)
        with self._cache_lock:
            self._lookup_cache[clean_ip] = (now + self._cache_ttl_sec, res)
            self._lookup_cache.move_to_end(clean_ip)
            while len(self._lookup_cache) > self._cache_max_entries:
                self._lookup_cache.popitem(last=False)

        if record_stats and res.country_code:
            self._count_source(res.source)
        return res

    def country_from_ip_db(self, ip: str) -> str:
        """Страна по IP локально (IPinfo Lite, затем geoip2fast). Внешних запросов нет."""
        return self.lookup_ip_db(ip, record_stats=True).country_code

    def classify_country(
        self,
        *,
        ip: str,
        trusted_proxy: bool,
        peer_host: str,
        headers: Mapping[str, str],
    ) -> str:
        """Определяет код страны с сохранением правил доверия к Cloudflare/proxy headers."""
        self.note_connection(trusted_proxy=trusted_proxy, peer_host=peer_host, headers=headers)
        if trusted_proxy:
            cc = str(headers.get("cf-ipcountry") or "").strip().upper()
            if is_valid_country_code(cc):
                self._count_source("cloudflare")
                return cc
        with contextlib.suppress(ValueError):
            addr = ipaddress.ip_address(ip)
            if addr.is_loopback or addr.is_private:
                self._count_source("local")
                return "LOCAL"
        cc = self.country_from_ip_db(ip)
        if not cc:
            self._count_source("unresolved")
        return cc or "DIRECT"
