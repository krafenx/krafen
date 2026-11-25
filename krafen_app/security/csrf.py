"""CSRF-защита, доверие proxy-заголовкам, определение IP, cookie и CSP/security headers."""

from __future__ import annotations

import contextlib
import ipaddress
import re
from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from krafen_app.config import Settings

CLOUDFLARE_NETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)

SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}(?::\d{1,5})?$")


def parse_extra_trusted_nets(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    if not raw or raw in {"0", "1", "true", "false", "yes", "no", "on", "off", "auto"}:
        return ()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        with contextlib.suppress(ValueError):
            nets.append(ipaddress.ip_network(item, strict=False))
    return tuple(nets)


def security_headers(
    nonce: str | None = None,
    *,
    is_https: bool = False,
    allow_frame: bool = False,
) -> dict[str, str]:
    script_src = "script-src 'self'"
    if nonce:
        script_src += f" 'nonce-{nonce}'"
    style_src = "'self' 'unsafe-inline' https://fonts.googleapis.com"
    csp_parts = [
        "default-src 'self'",
        "base-uri 'self'",
        "object-src 'none'",
        "form-action 'self'",
        script_src,
        f"style-src {style_src}",
        f"style-src-elem {style_src}",
        "style-src-attr 'unsafe-inline'",
        "font-src 'self' https://fonts.gstatic.com data:",
        "img-src 'self' data: https:",
        "media-src 'self' blob: https:",
        "worker-src 'self' blob:",
        "frame-src 'self' https://drive.google.com https://*.google.com https://*.googleusercontent.com",
        "connect-src 'self'",
    ]
    if not allow_frame:
        csp_parts.append("frame-ancestors 'self'")
    out = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Cross-Origin-Opener-Policy": "same-origin-allow-popups",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
        "Content-Security-Policy": "; ".join(csp_parts),
    }
    if not allow_frame:
        out["X-Frame-Options"] = "SAMEORIGIN"
    if is_https:
        out["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return out


class SecurityContext:
    """Проверяет origin/CSRF, доверенные proxy и формирует безопасные cookie."""

    def __init__(self, settings_provider: Callable[[], Settings]) -> None:
        self._settings_provider = settings_provider

    def _cfg(self) -> Settings:
        return self._settings_provider()

    def is_trusted_proxy_peer(self, request: Request) -> bool:
        trust_mode = self._cfg().trust_proxy_mode
        if trust_mode in {"0", "false", "no", "off"}:
            return False
        if trust_mode in {"1", "true", "yes", "on"}:
            return True
        peer = request.client.host if request.client else ""
        if not peer:
            return False
        if peer in {"testclient", "localhost"}:
            return True
        extra_nets = parse_extra_trusted_nets(trust_mode)
        try:
            ip = ipaddress.ip_address(peer)
            if extra_nets:
                return any(ip in net for net in extra_nets) or ip.is_loopback
            if ip.is_loopback or ip.is_private or ip.is_link_local:
                return True
            return any(ip in net for net in CLOUDFLARE_NETS)
        except ValueError:
            return False

    def is_cloudflare_peer(self, request: Request) -> bool:
        if self._cfg().trust_proxy_mode in {"0", "false", "no", "off"}:
            return False
        peer = request.client.host if request.client else ""
        if not peer:
            return False
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(peer)
            return any(ip in net for net in CLOUDFLARE_NETS)
        return False

    def effective_request_host(self, request: Request) -> str:
        candidates: list[str] = []
        if self.is_trusted_proxy_peer(request):
            xfh = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
            if xfh:
                candidates.append(xfh)
        raw_host = (request.headers.get("host") or request.url.netloc or "").split(",")[0].strip()
        if raw_host:
            candidates.append(raw_host)
        for h in candidates:
            if SAFE_HOST_RE.fullmatch(h):
                return h.lower()
        return f"localhost:{self._cfg().port}"

    def is_e2b_preview_request(self, request: Request) -> bool:
        if not self._cfg().allow_e2b_preview:
            return False
        host_only = self.effective_request_host(request).split(":", 1)[0]
        return host_only.endswith(".e2b.app")

    def is_https_request(self, request: Request) -> bool:
        if self.is_trusted_proxy_peer(request):
            proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
            if proto:
                return proto == "https"
        return request.url.scheme == "https"

    def client_ip(self, request: Request) -> str:
        if self.is_trusted_proxy_peer(request):
            forwarded = ""
            if self.is_cloudflare_peer(request):
                forwarded = request.headers.get("cf-connecting-ip") or ""
            if not forwarded:
                forwarded = (
                    request.headers.get("x-real-ip")
                    or request.headers.get("x-forwarded-for")
                    or ""
                )
            if forwarded:
                cand = forwarded.split(",")[0].strip()[:80]
                with contextlib.suppress(ValueError):
                    return str(ipaddress.ip_address(cand))
        return request.client.host if request.client else "unknown"

    def require_same_origin(self, request: Request) -> None:
        """Защита от CSRF для state-changing запросов."""
        allow_e2b_iframe = self.is_e2b_preview_request(request)
        sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none") and not allow_e2b_iframe:
            raise HTTPException(status_code=403, detail={"error": "csrf_blocked"})

        origin = (request.headers.get("origin") or "").strip()
        if origin == "null":
            raise HTTPException(status_code=403, detail={"error": "csrf_blocked"})
        if origin:
            parsed_origin = urlsplit(origin)
            origin_host = (parsed_origin.netloc or "").strip().lower()
            allowed_hosts = {self.effective_request_host(request)}
            public_origin = self._cfg().public_origin
            if public_origin:
                pub_host = (urlsplit(public_origin).netloc or "").strip().lower()
                if pub_host:
                    allowed_hosts.add(pub_host)
            if not origin_host or (origin_host not in allowed_hosts and not allow_e2b_iframe):
                raise HTTPException(status_code=403, detail={"error": "csrf_blocked"})
        elif sec_site != "same-origin" and not allow_e2b_iframe:
            raise HTTPException(status_code=403, detail={"error": "csrf_blocked"})

    def cookie_header(self, request: Request, name: str, value: str, max_age: int, path: str = "/") -> str:
        https = self.is_https_request(request)
        mode = self._cfg().secure_cookies_mode
        if mode == "1":
            secure = True
        elif mode == "0":
            secure = False
        else:
            secure = https

        in_iframe = request.headers.get("sec-fetch-dest", "").lower() == "iframe"
        same_site = "None" if (in_iframe and secure and self.is_e2b_preview_request(request)) else "Lax"

        parts = [f"{name}={value}", f"Max-Age={max_age}", f"Path={path}", "HttpOnly", f"SameSite={same_site}"]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)
