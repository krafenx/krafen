"""Интеграция с публичным Google Drive (Drive v3 API, embeddedfolderview HTML и direct download)."""

from __future__ import annotations

import contextlib
import html
import io
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import requests

GOOGLE_DRIVE_API_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GOOGLE_DRIVE_EMBEDDED_URL = "https://drive.google.com/embeddedfolderview"
GOOGLE_DRIVE_DOWNLOAD_URL = "https://drive.usercontent.google.com/download"

SAFE_GDRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")
SAFE_GDRIVE_UUID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SAFE_STREAM_MIMES = frozenset(
    {
        "video/mp4",
        "video/webm",
        "video/x-matroska",
        "video/quicktime",
        "video/mp2t",
        "application/octet-stream",
    }
)

_FLIP_TITLE_RE = re.compile(r'<div[^>]*class="flip-entry-title"[^>]*>([\s\S]*?)</div>', re.IGNORECASE)
_FLIP_FOLDER_HREF_RE = re.compile(
    r'href="https://drive\.google\.com/(?:drive/(?:u/\d+/)?folders/|folderview\?id=)([A-Za-z0-9_-]{10,})',
    re.IGNORECASE,
)
_FLIP_FILE_HREF_RE = re.compile(
    r'href="https://(?:drive|docs)\.google\.com/(?:file/d/|open\?id=)([A-Za-z0-9_-]{10,})',
    re.IGNORECASE,
)


class GDriveError(RuntimeError):
    """Базовая контролируемая ошибка интеграции Google Drive без утечки секретов."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "gdrive_error",
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable


class GDriveHTTPError(GDriveError):
    """Ошибка HTTP-ответа Google Drive (403, 404, 429, 5xx)."""

    def __init__(self, status_code: int, message: str | None = None) -> None:
        if status_code == 429:
            kind, retryable = "rate_limited", True
        elif status_code in (401, 403):
            kind, retryable = "forbidden", False
        elif status_code == 404:
            kind, retryable = "not_found", False
        elif status_code >= 500:
            kind, retryable = "upstream_5xx", True
        else:
            kind, retryable = "http_error", False
        super().__init__(
            message or f"Google Drive HTTP {status_code}",
            kind=kind,
            status_code=status_code,
            retryable=retryable,
        )


class GDriveTimeoutError(GDriveError):
    """Таймаут сетевого обращения к Google Drive."""

    def __init__(self, message: str = "Google Drive request timed out") -> None:
        super().__init__(message, kind="timeout", status_code=None, retryable=True)


class GDriveNetworkError(GDriveError):
    """Сетевая ошибка при обращении к Google Drive."""

    def __init__(self, message: str = "Google Drive network error") -> None:
        super().__init__(message, kind="network_error", status_code=None, retryable=True)


class GDriveInvalidResponseError(GDriveError):
    """Некорректный или усечённый ответ Google Drive."""

    def __init__(self, message: str = "Invalid Google Drive response") -> None:
        super().__init__(message, kind="invalid_response", status_code=None, retryable=False)


@dataclass(frozen=True)
class GDriveFolderListing:
    """Нормализованный результат чтения папки Google Drive."""

    ok: bool
    entries: list[dict[str, Any]]
    used_api_key: bool = False
    error_kind: str = ""
    status_code: int | None = None


@dataclass
class GDriveStreamResponse:
    """Открытый upstream-поток Google Drive с освобождением response и HTTP-сессии."""

    status_code: int
    media_type: str
    headers: dict[str, str]
    _response: Any
    _session: Any
    _closed: bool = field(default=False, init=False, repr=False)

    def iter_chunks(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        return self._response.iter_content(chunk_size=chunk_size)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._response.close()
        with contextlib.suppress(Exception):
            self._session.close()


def is_safe_gdrive_id(value: str) -> bool:
    """Проверяет формат идентификатора файла или папки Google Drive."""
    return bool(value and SAFE_GDRIVE_ID_RE.fullmatch(value))


def sanitize_gdrive_id(raw_id: Any) -> str:
    """Извлекает допустимый ID Google Drive из сырого идентификатора или ссылки."""
    val = str(raw_id or "").strip()
    if not val:
        return ""
    if is_safe_gdrive_id(val):
        return val
    for pat in (
        r"(?:/d/|/folders/|[?&]id=)([A-Za-z0-9_-]{10,80})",
    ):
        m = re.search(pat, val)
        if m and is_safe_gdrive_id(m.group(1)):
            return m.group(1)
    return ""


def format_size_bytes(num_bytes: int | float) -> str:
    """Форматирует размер видеофайла в человекочитаемую строку."""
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


def parse_drive_filename(raw_name: str, fallback_key: str) -> dict[str, str]:
    """Разбирает имя одиночного видеофайла на Google Drive в метаданные VOD."""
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
    """Разбирает имя подпапки эфира на Google Drive в id, fallback-название и `sort_key`."""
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


def parse_embedded_folder_html(html_text: str) -> list[dict[str, Any]]:
    """Парсит файлы и подпапки из `https://drive.google.com/embeddedfolderview?id=...#list`."""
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


def read_response_prefix(resp: Any, max_bytes: int = 131072) -> str:
    """Читает префикс тела ответа через `iter_content` без утечки сетевых исключений."""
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


def extract_safe_gdrive_uuid(sample: str) -> str:
    """Извлекает подтверждающий `uuid` со страницы предупреждения Google Drive."""
    uuid_m = re.search(r'name="uuid"\s+value="([^"]+)"', sample)
    if not uuid_m:
        return ""
    cand = uuid_m.group(1).strip()
    return cand if SAFE_GDRIVE_UUID_RE.fullmatch(cand) else ""


def _parse_gdrive_api_files(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise GDriveInvalidResponseError("Google Drive JSON response is not an object")
    out: list[dict[str, Any]] = []
    for f in payload.get("files") or []:
        if not isinstance(f, dict):
            continue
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
        out.append({"id": fid, "name": fname, "kind": kind, "size": fsize})
    return out


class GDriveClient:
    """HTTP-клиент публичных папок Google Drive и Google Drive API v3 без SQL и состояния БД."""

    def __init__(
        self,
        *,
        api_key_provider: Callable[[], str] = lambda: "",
        http_get: Callable[..., Any] | None = None,
        session_factory: Callable[[], Any] | None = None,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 1,
        retry_delay_s: float = 0.25,
        max_api_pages: int = 10,
    ) -> None:
        self._api_key_provider = api_key_provider
        self._http_get = http_get
        self._session_factory = session_factory
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn
        self._max_retries = max(0, int(max_retries))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._max_api_pages = max(1, int(max_api_pages))
        self._uuid_lock = threading.Lock()
        self._uuid_cache: dict[str, tuple[float, str]] = {}
        self._unreachable_lock = threading.Lock()
        self._unreachable_until = 0.0

    def _get(self, url: str, **kwargs: Any) -> Any:
        fn = self._http_get or requests.get
        return fn(url, **kwargs)

    def _new_session(self) -> Any:
        factory = self._session_factory or requests.Session
        return factory()

    def has_api_key(self) -> bool:
        return bool((self._api_key_provider() or "").strip())

    def _request_with_retry(self, fn: Callable[[], Any]) -> Any:
        last_err: GDriveError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                return fn()
            except GDriveError as exc:
                last_err = exc
                if not exc.retryable or attempt >= self._max_retries:
                    raise
            except requests.Timeout as exc:
                last_err = GDriveTimeoutError(str(exc) or "Google Drive request timed out")
                if attempt >= self._max_retries:
                    raise last_err from exc
            except (requests.RequestException, OSError) as exc:
                last_err = GDriveNetworkError("Google Drive connection failed")
                if attempt >= self._max_retries:
                    raise last_err from exc
            if self._retry_delay_s > 0:
                self._sleep_fn(self._retry_delay_s)
        assert last_err is not None
        raise last_err

    def fetch_folder_entries(self, folder_id: str) -> tuple[list[dict[str, Any]], bool]:
        """Получает список файлов и подпапок папки Google Drive, выбрасывая `GDriveError` при сбое."""
        if not is_safe_gdrive_id(folder_id):
            raise GDriveError("Invalid Google Drive folder ID", kind="invalid_id", retryable=False)

        api_key = (self._api_key_provider() or "").strip()
        if api_key:
            items: list[dict[str, Any]] = []
            page_token = ""
            for _ in range(self._max_api_pages):
                params: dict[str, Any] = {
                    "q": f"'{folder_id}' in parents and trashed = false",
                    "fields": "nextPageToken,files(id,name,mimeType,size)",
                    "pageSize": 200,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                    "key": api_key,
                }
                if page_token:
                    params["pageToken"] = page_token

                def _call_api(req_params: dict[str, Any] = params) -> Any:
                    resp = self._get(
                        GOOGLE_DRIVE_API_FILES_URL,
                        params=req_params,
                        headers={"User-Agent": "KrafenSite/1.0"},
                        timeout=10,
                    )
                    if not getattr(resp, "ok", False):
                        raise GDriveHTTPError(int(getattr(resp, "status_code", 502) or 502))
                    return resp.json()

                payload = self._request_with_retry(_call_api)
                items.extend(_parse_gdrive_api_files(payload))
                page_token = str(payload.get("nextPageToken") or "").strip()
                if not page_token:
                    return items, True
            raise GDriveInvalidResponseError("Google Drive pagination exceeded maximum page limit")

        def _call_embedded() -> str:
            res = self._get(
                f"{GOOGLE_DRIVE_EMBEDDED_URL}?id={folder_id}#list",
                headers={"User-Agent": "Mozilla/5.0 (compatible; KrafenSite/1.0)"},
                timeout=10,
            )
            if not getattr(res, "ok", False):
                raise GDriveHTTPError(int(getattr(res, "status_code", 502) or 502))
            return str(getattr(res, "text", "") or "")

        body = self._request_with_retry(_call_embedded)
        if "flip-entries" not in body and "flip-entry" not in body:
            raise GDriveInvalidResponseError("Google Drive embedded folder markup missing")
        return parse_embedded_folder_html(body), False

    def list_folder(self, folder_id: str) -> GDriveFolderListing:
        """Безопасно получает список папки Google Drive без неперехваченных исключений."""
        if not is_safe_gdrive_id(folder_id):
            return GDriveFolderListing(ok=False, entries=[], used_api_key=self.has_api_key(), error_kind="invalid_id")
        try:
            entries, used_api = self.fetch_folder_entries(folder_id)
            return GDriveFolderListing(ok=True, entries=entries, used_api_key=used_api)
        except GDriveError as exc:
            return GDriveFolderListing(
                ok=False,
                entries=[],
                used_api_key=self.has_api_key(),
                error_kind=exc.kind,
                status_code=exc.status_code,
            )
        except Exception:
            return GDriveFolderListing(
                ok=False,
                entries=[],
                used_api_key=self.has_api_key(),
                error_kind="unexpected_error",
            )

    def probe_file_size(self, drive_id: str) -> int:
        """Определяет точный размер файла на Google Drive по 1-байтовому Range-запросу."""
        if not is_safe_gdrive_id(drive_id):
            return 0
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
            "Range": "bytes=0-0",
        }
        params: dict[str, str] = {"id": drive_id, "export": "download", "confirm": "t"}
        session = self._new_session()
        try:
            resp = session.get(GOOGLE_DRIVE_DOWNLOAD_URL, params=params, headers=headers, stream=True, timeout=(3, 8))
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype:
                sample = read_response_prefix(resp)
                resp.close()
                found_uuid = extract_safe_gdrive_uuid(sample)
                if not found_uuid:
                    return 0
                params["uuid"] = found_uuid
                resp = session.get(GOOGLE_DRIVE_DOWNLOAD_URL, params=params, headers=headers, stream=True, timeout=(3, 8))
            cr = resp.headers.get("Content-Range") or ""
            cl = resp.headers.get("Content-Length") or ""
            status_code = int(getattr(resp, "status_code", 0) or 0)
            resp.close()
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                return int(m.group(1))
            if status_code == 200 and cl.isdigit():
                return int(cl)
        except Exception:
            return 0
        finally:
            session.close()
        return 0

    def download_small_bytes(self, drive_id: str, max_bytes: int = 8 * 1024 * 1024) -> bytes | None:
        """Скачивает небольшой публичный файл Google Drive (`meta.json`, `chat.jsonl`, `thumb.jpg`)."""
        if not is_safe_gdrive_id(drive_id):
            return None
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        }
        params: dict[str, str] = {"id": drive_id, "export": "download", "confirm": "t"}
        session = self._new_session()
        try:
            resp = session.get(GOOGLE_DRIVE_DOWNLOAD_URL, params=params, headers=headers, stream=True, timeout=(4, 15))
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype:
                sample = read_response_prefix(resp)
                resp.close()
                found_uuid = extract_safe_gdrive_uuid(sample)
                if not found_uuid:
                    return None
                params["uuid"] = found_uuid
                resp = session.get(GOOGLE_DRIVE_DOWNLOAD_URL, params=params, headers=headers, stream=True, timeout=(4, 15))
                ctype = (resp.headers.get("content-type") or "").lower()

            if getattr(resp, "status_code", 500) >= 400 or "text/html" in ctype:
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

    # ---------- Временный кэш UUID подтверждения и кулдаун для превью/потока ----------

    def cache_uuid(self, drive_id: str, uuid_val: str, ttl: float = 1200.0) -> None:
        if not SAFE_GDRIVE_UUID_RE.fullmatch(uuid_val):
            return
        now = self._now_fn()
        with self._uuid_lock:
            if len(self._uuid_cache) > 512:
                expired = [k for k, v in self._uuid_cache.items() if v[0] <= now]
                for k in expired:
                    self._uuid_cache.pop(k, None)
                if len(self._uuid_cache) > 512:
                    self._uuid_cache.pop(next(iter(self._uuid_cache)))
            self._uuid_cache[drive_id] = (now + ttl, uuid_val)

    def get_cached_uuid(self, drive_id: str) -> str:
        now = self._now_fn()
        with self._uuid_lock:
            entry = self._uuid_cache.get(drive_id)
            if entry and entry[0] > now and SAFE_GDRIVE_UUID_RE.fullmatch(entry[1]):
                return entry[1]
        return ""

    def clear_cached_uuid(self, drive_id: str) -> None:
        with self._uuid_lock:
            self._uuid_cache.pop(drive_id, None)

    def is_unreachable(self) -> bool:
        with self._unreachable_lock:
            return self._now_fn() < self._unreachable_until

    def mark_unreachable(self, cooldown_s: float = 25.0) -> None:
        with self._unreachable_lock:
            self._unreachable_until = self._now_fn() + max(0.0, float(cooldown_s))

    def resolve_direct_url(self, drive_id: str) -> str | None:
        """Возвращает прямую ссылку скачивания Google Drive (для генерации превью ffmpeg)."""
        if not is_safe_gdrive_id(drive_id) or self.is_unreachable():
            return None
        cached_uuid = self.get_cached_uuid(drive_id)
        if cached_uuid:
            return f"{GOOGLE_DRIVE_DOWNLOAD_URL}?id={drive_id}&export=download&confirm=t&uuid={cached_uuid}"

        params = {"id": drive_id, "export": "download", "confirm": "t"}
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Range": "bytes=0-1023",
        }
        try:
            with self._get(GOOGLE_DRIVE_DOWNLOAD_URL, params=params, headers=headers, stream=True, timeout=(3, 10)) as r:
                ctype = (r.headers.get("content-type") or "").lower()
                if "text/html" in ctype:
                    sample = read_response_prefix(r)
                    found_uuid = extract_safe_gdrive_uuid(sample)
                    if found_uuid:
                        self.cache_uuid(drive_id, found_uuid)
                        return f"{GOOGLE_DRIVE_DOWNLOAD_URL}?id={drive_id}&export=download&confirm=t&uuid={found_uuid}"
                    return None
                if getattr(r, "status_code", 500) in (200, 206):
                    return f"{GOOGLE_DRIVE_DOWNLOAD_URL}?id={drive_id}&export=download&confirm=t"
        except (requests.RequestException, OSError):
            self.mark_unreachable(25.0)
        return None

    def open_stream(
        self,
        drive_id: str,
        *,
        method: str = "GET",
        range_header: str = "",
    ) -> GDriveStreamResponse:
        """Открывает потоковое GET/HEAD-соединение к видео Google Drive с поддержкой `Range`."""
        if not is_safe_gdrive_id(drive_id):
            raise GDriveError("Invalid Google Drive ID", kind="invalid_id", retryable=False)

        req_method = method.upper()
        cached_uuid = self.get_cached_uuid(drive_id)
        req_headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        }
        if range_header:
            req_headers["Range"] = range_header

        params: dict[str, str] = {"id": drive_id, "export": "download", "confirm": "t"}
        if cached_uuid:
            params["uuid"] = cached_uuid

        session = self._new_session()
        upstream = None
        try:
            upstream = session.request(
                "GET" if req_method == "HEAD" and not cached_uuid else req_method,
                GOOGLE_DRIVE_DOWNLOAD_URL,
                params=params,
                headers=req_headers,
                stream=True,
                timeout=(4, 30),
            )
            ctype = (upstream.headers.get("content-type") or "").lower()
            if "text/html" in ctype:
                if cached_uuid:
                    self.clear_cached_uuid(drive_id)
                html_sample = read_response_prefix(upstream)
                upstream.close()
                upstream = None
                found_uuid = extract_safe_gdrive_uuid(html_sample)
                if not found_uuid and req_method == "HEAD" and cached_uuid:
                    probe_params = {"id": drive_id, "export": "download", "confirm": "t"}
                    probe_headers = dict(req_headers)
                    probe_headers.setdefault("Range", "bytes=0-1023")
                    with session.get(
                        GOOGLE_DRIVE_DOWNLOAD_URL,
                        params=probe_params,
                        headers=probe_headers,
                        stream=True,
                        timeout=(4, 15),
                    ) as probe:
                        if "text/html" in (probe.headers.get("content-type") or "").lower():
                            found_uuid = extract_safe_gdrive_uuid(read_response_prefix(probe))
                if found_uuid:
                    self.cache_uuid(drive_id, found_uuid)
                    params["uuid"] = found_uuid
                    upstream = session.request(
                        req_method,
                        GOOGLE_DRIVE_DOWNLOAD_URL,
                        params=params,
                        headers=req_headers,
                        stream=True,
                        timeout=(4, 30),
                    )
                    ctype = (upstream.headers.get("content-type") or "").lower()

            if upstream is None:
                raise GDriveInvalidResponseError("Google Drive confirmation challenge did not yield UUID")

            status_raw = int(getattr(upstream, "status_code", 502) or 502)
            if status_raw >= 400 or "text/html" in ctype:
                raise GDriveHTTPError(status_raw if status_raw >= 400 else 502)

            out_headers: dict[str, str] = {}
            for h_name in ("Content-Length", "Content-Range"):
                val = upstream.headers.get(h_name)
                if val:
                    out_headers[h_name] = str(val)
            raw_mime = (upstream.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            media_type = raw_mime if raw_mime in SAFE_STREAM_MIMES else "video/mp4"
            status_code = status_raw if status_raw in (200, 206) else 200
            return GDriveStreamResponse(
                status_code=status_code,
                media_type=media_type,
                headers=out_headers,
                _response=upstream,
                _session=session,
            )
        except GDriveError:
            if upstream is not None:
                with contextlib.suppress(Exception):
                    upstream.close()
            with contextlib.suppress(Exception):
                session.close()
            raise
        except requests.Timeout as exc:
            if upstream is not None:
                with contextlib.suppress(Exception):
                    upstream.close()
            with contextlib.suppress(Exception):
                session.close()
            raise GDriveTimeoutError("Google Drive stream timed out") from exc
        except (requests.RequestException, OSError) as exc:
            if upstream is not None:
                with contextlib.suppress(Exception):
                    upstream.close()
            with contextlib.suppress(Exception):
                session.close()
            raise GDriveNetworkError("Google Drive stream network failure") from exc

    def fetch_thumbnail_image(
        self,
        drive_id: str,
        *,
        thumb_drive_id: str = "",
        max_bytes: int = 4 * 1024 * 1024,
    ) -> bytes | None:
        """Загружает публичное изображение превью Google Drive (`thumbnail`/`lh3`) с лимитом размера."""
        if not is_safe_gdrive_id(drive_id) or self.is_unreachable():
            return None
        candidate_urls: list[str] = []
        if thumb_drive_id and is_safe_gdrive_id(thumb_drive_id):
            candidate_urls.append(f"https://drive.google.com/thumbnail?id={thumb_drive_id}&sz=w960")
            candidate_urls.append(f"https://lh3.googleusercontent.com/d/{thumb_drive_id}=w960")
        candidate_urls.append(f"https://drive.google.com/thumbnail?id={drive_id}&sz=w960")
        candidate_urls.append(f"https://lh3.googleusercontent.com/d/{drive_id}=w960")

        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
        }
        for candidate_url in candidate_urls:
            session = self._new_session()
            try:
                resp = session.get(candidate_url, headers=headers, stream=True, timeout=(3, 10))
                ctype = (resp.headers.get("content-type") or "").lower()
                if getattr(resp, "status_code", 500) != 200 or not ctype.startswith("image/"):
                    resp.close()
                    continue
                buf = io.BytesIO()
                total = 0
                oversized = False
                for chunk in resp.iter_content(chunk_size=32 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        oversized = True
                        break
                    buf.write(chunk)
                resp.close()
                payload = buf.getvalue()
                if not oversized and len(payload) > 512:
                    return payload
            except (requests.RequestException, OSError):
                continue
            finally:
                with contextlib.suppress(Exception):
                    session.close()
        return None
