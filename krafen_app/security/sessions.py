"""Управление админ-сессиями, HMAC-подписями, отзывом токенов и проверкой доступа."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable

from fastapi import HTTPException, Request

from krafen_app.config import DEFAULT_PROFILE, PROFILES, profile_spec
from krafen_app.repositories.auth_repository import AuthRepository


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class SessionManager:
    """Инкапсулирует HMAC-сессии профилей, продление и кэшируемый отзыв nonce."""

    def __init__(
        self,
        auth_repo: AuthRepository,
        *,
        secret_key_provider: Callable[[], str],
        profile_passwords_provider: Callable[[], dict[str, str]],
        admin_password_provider: Callable[[], str],
        session_ttl_seconds: int | Callable[[], int] = 30 * 24 * 60 * 60,
        session_renew_after_seconds: int | Callable[[], int] = 24 * 60 * 60,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._auth_repo = auth_repo
        self._secret_key_provider = secret_key_provider
        self._profile_passwords_provider = profile_passwords_provider
        self._admin_password_provider = admin_password_provider
        self._ttl_provider = session_ttl_seconds
        self._renew_after_provider = session_renew_after_seconds
        self._now_fn = now_fn
        self._revoked_lock = threading.Lock()
        self._revoked_sessions: dict[str, int] = {}
        self._revoked_loaded = False

    def _ttl(self) -> int:
        return int(self._ttl_provider() if callable(self._ttl_provider) else self._ttl_provider)

    def _renew_after(self) -> int:
        return int(
            self._renew_after_provider() if callable(self._renew_after_provider) else self._renew_after_provider
        )

    def reset_revoked_cache(self) -> None:
        with self._revoked_lock:
            self._revoked_sessions.clear()
            self._revoked_loaded = False

    def ensure_revoked_loaded(self) -> None:
        if self._revoked_loaded:
            return
        now = int(self._now_fn())
        with self._revoked_lock:
            if self._revoked_loaded:
                return
            with contextlib.suppress(Exception):
                self._revoked_sessions.update(self._auth_repo.load_active_revoked_sessions(now))
            self._revoked_loaded = True

    def hmac_key(self, profile: str = DEFAULT_PROFILE) -> bytes:
        secret_key = self._secret_key_provider()
        passwords = self._profile_passwords_provider()
        password = passwords.get(profile, self._admin_password_provider())
        pwd_fp = hashlib.sha256(password.encode("utf-8")).hexdigest() if password else ""
        # Для основного профиля ключ остаётся прежним, чтобы уже выданные cookie не слетели.
        if profile == DEFAULT_PROFILE:
            return f"{secret_key}:{pwd_fp}".encode("utf-8")
        return f"{secret_key}:{profile}:{pwd_fp}".encode("utf-8")

    def sign(self, value: str, profile: str = DEFAULT_PROFILE) -> str:
        return b64url(hmac.new(self.hmac_key(profile), value.encode(), hashlib.sha256).digest())

    def create_session(self, profile: str = DEFAULT_PROFILE) -> str:
        payload = b64url(
            json.dumps(
                {
                    "exp": int(self._now_fn()) + self._ttl(),
                    "nonce": secrets.token_hex(16),
                    "p": profile,
                },
                separators=(",", ":"),
            ).encode()
        )
        return f"{payload}.{self.sign(payload, profile)}"

    def verify_session(self, token: str | None, profile: str = DEFAULT_PROFILE) -> bool:
        password = self._profile_passwords_provider().get(profile, "")
        if not token or not password or len(token) > 512:
            return False
        self.ensure_revoked_loaded()
        try:
            payload, signature = token.split(".", 1)
            if not constant_time_equal(signature, self.sign(payload, profile)):
                return False
            data = json.loads(b64url_decode(payload))
            now = int(self._now_fn())
            exp = int(data.get("exp", 0))
            nonce = str(data.get("nonce") or "")
            if exp <= now or not nonce:
                return False
            # Cookie другого профиля не должна давать доступ к этому.
            if str(data.get("p") or DEFAULT_PROFILE) != profile:
                return False
            with self._revoked_lock:
                if nonce in self._revoked_sessions:
                    return False
            return True
        except Exception:
            return False

    def session_needs_renewal(self, token: str | None, profile: str = DEFAULT_PROFILE) -> bool:
        """True, если сессия валидна, но выдана достаточно давно для продления."""
        if not token or len(token) > 512 or "." not in token:
            return False
        try:
            payload, signature = token.split(".", 1)
            if not constant_time_equal(signature, self.sign(payload, profile)):
                return False
            data = json.loads(b64url_decode(payload))
            exp = int(data.get("exp", 0))
            issued = exp - self._ttl()
            return (self._now_fn() - issued) > self._renew_after()
        except Exception:
            return False

    def revoke_session(self, token: str | None, profile: str = DEFAULT_PROFILE) -> None:
        if not token or len(token) > 512 or "." not in token:
            return
        self.ensure_revoked_loaded()
        try:
            payload, signature = token.split(".", 1)
            if not constant_time_equal(signature, self.sign(payload, profile)):
                return
            data = json.loads(b64url_decode(payload))
            nonce = str(data.get("nonce") or "")
            exp = int(data.get("exp", 0))
            now = int(self._now_fn())
            if not nonce or exp <= now:
                return
            with self._revoked_lock:
                expired = [k for k, v in self._revoked_sessions.items() if v <= now]
                for k in expired:
                    self._revoked_sessions.pop(k, None)
                if len(self._revoked_sessions) >= 2048:
                    self._revoked_sessions.pop(next(iter(self._revoked_sessions)))
                self._revoked_sessions[nonce] = exp
            with contextlib.suppress(Exception):
                self._auth_repo.save_revoked_session(nonce, exp, now)
        except Exception:
            return

    @staticmethod
    def request_profile(request: Request) -> str:
        hinted = str(request.headers.get("x-krafen-profile") or "").strip().lower()
        return hinted if hinted in PROFILES else DEFAULT_PROFILE

    def session_cookie_name(self, request: Request) -> str:
        return profile_spec(self.request_profile(request))["cookie"]

    def require_admin(self, request: Request, profile: str | None = None) -> None:
        target_profile = profile or self.request_profile(request)
        cookie_name = profile_spec(target_profile)["cookie"]
        if not self.verify_session(request.cookies.get(cookie_name), target_profile):
            raise HTTPException(status_code=401, detail={"error": "unauthorized"})

    @staticmethod
    def require_recorder_auth(request: Request, recorder_token: str) -> None:
        if not recorder_token:
            raise HTTPException(status_code=503, detail="recorder_token_not_configured")
        raw = (request.headers.get("x-recorder-token") or "").strip()
        if not raw:
            auth_h = (request.headers.get("authorization") or "").strip()
            if auth_h.lower().startswith("bearer "):
                raw = auth_h[7:].strip()
        if not raw or not hmac.compare_digest(raw, recorder_token):
            raise HTTPException(status_code=401, detail="invalid_recorder_token")
