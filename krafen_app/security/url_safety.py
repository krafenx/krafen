"""Валидация текста, URL и защита от SSRF (публичные HTTP URL, Web Push endpoints, прокси изображений)."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests

ALLOWED_PUSH_HOSTS = {
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "push.services.mozilla.com",
    "updates-push.services.mozilla.com",
}

ALLOWED_PUSH_SUFFIXES = (
    ".notify.windows.com",
    ".push.apple.com",
    ".push.samsungosp.com",
    ".push.opera.com",
)

PROXY_IMG_HOSTS = frozenset(
    {
        "cdn.discordapp.com",
        "media.discordapp.net",
        "shikimori.io",
        "shikimori.one",
        "nyaa.shikimori.one",
        "desu.shikimori.one",
        "dere.shikimori.one",
        "kawai.shikimori.one",
        "image.tmdb.org",
        "images.igdb.com",
        "i.scdn.co",
        "lastfm.freetls.fastly.net",
        "lastfm-img2.akamaized.net",
        "static-cdn.jtvnw.net",
        "drive.google.com",
        "lh3.googleusercontent.com",
        "images.weserv.nl",
        "m.media-amazon.com",
    }
)


def text(value: Any, max_len: int = 200) -> str:
    """Нормализует произвольное значение в обрезанную строку."""
    return str(value or "").strip()[:max_len]


def clean_url(value: Any, max_len: int = 600) -> str | None:
    """Проверяет, что ссылка использует https:// и не содержит управляющих символов."""
    url = text(value, max_len)
    if not url or not url.startswith("https://"):
        return None
    if any(ch in url for ch in ("\r", "\n", "\t", " ", "<", ">", '"', "'")):
        return None
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return url


def _all_resolved_ips_are_global(host: str, port: int) -> bool:
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_global)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            continue
        if not resolved_ip.is_global:
            return False
    return True


def is_safe_public_http_url(raw_url: Any) -> str | None:
    """Проверяет публичный HTTPS URL и отсекает localhost/приватные/link-local/зарезервированные адреса."""
    cleaned = clean_url(raw_url, 2000)
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not _all_resolved_ips_are_global(host, port):
        return None
    return cleaned


def is_safe_push_endpoint(raw_url: Any) -> str | None:
    """Проверяет Web Push endpoint по allowlist провайдеров, порту 443 и глобальному IP."""
    cleaned = clean_url(raw_url, 2000)
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.port is not None and parsed.port != 443:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return None
    if host not in ALLOWED_PUSH_HOSTS and not any(host.endswith(sfx) for sfx in ALLOWED_PUSH_SUFFIXES):
        return None
    if not _all_resolved_ips_are_global(host, 443):
        return None
    return cleaned


def is_allowed_proxy_img_url(raw_url: str) -> bool:
    """Проверяет, что URL картинки относится к разрешённому домену для /api/img."""
    cleaned = clean_url(raw_url)
    if not cleaned:
        return False
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower().rstrip(".")
    return parsed.scheme == "https" and host in PROXY_IMG_HOSTS


def unwrap_checkable_url(raw_url: Any) -> str | None:
    """Извлекает внешний URL из прямой ссылки или прокси `/api/img?u=...`."""
    s = str(raw_url or "").strip()
    if not s:
        return None
    if s.startswith("/api/img?"):
        qs = parse_qs(urlsplit(s).query)
        inner = qs.get("u", [""])[0]
        return inner or None
    if s.startswith(("http://", "https://")):
        return s
    return None


def check_single_external_url(
    raw_url: str,
    *,
    session_factory: Callable[[], requests.Session] = requests.Session,
    validator: Callable[[Any], str | None] = is_safe_public_http_url,
) -> dict[str, Any]:
    """Проверяет доступность внешнего URL с защитой от SSRF на каждом редиректе."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; KrafenLinkCheck/1.0)"}
    cur = validator(raw_url)
    if not cur:
        return {"ok": False, "status": 0, "reason": "Небезопасный или неразрешённый URL"}

    session = session_factory()
    try:
        for _hop in range(4):
            try:
                res = session.head(cur, headers=headers, timeout=5, allow_redirects=False)
                if res.status_code in (403, 405, 501, 999):
                    res.close()
                    res = session.get(cur, headers=headers, timeout=5, allow_redirects=False, stream=True)
            except requests.Timeout:
                return {"ok": False, "status": 0, "reason": "Таймаут (5с)"}
            except requests.RequestException as exc:
                return {"ok": False, "status": 0, "reason": text(type(exc).__name__, 80)}

            try:
                code = int(res.status_code)
                if code in (301, 302, 303, 307, 308):
                    loc = res.headers.get("location") or ""
                    if not loc:
                        return {"ok": False, "status": code, "reason": f"HTTP {code} без Location"}
                    next_abs = (
                        loc
                        if loc.startswith(("http://", "https://"))
                        else urlsplit(cur)
                        ._replace(path=loc if loc.startswith("/") else "/" + loc, query="", fragment="")
                        .geturl()
                    )
                    safe_next = validator(next_abs)
                    if not safe_next:
                        return {"ok": False, "status": code, "reason": "Редирект на приватный/недопустимый узел"}
                    cur = safe_next
                    continue
                if code < 400:
                    return {"ok": True, "status": code, "reason": "ok"}
                return {"ok": False, "status": code, "reason": f"HTTP {code}"}
            finally:
                res.close()
        return {"ok": False, "status": 310, "reason": "Слишком много редиректов"}
    finally:
        session.close()
