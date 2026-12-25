"""Тесты Среза 2 (P1): Backup ZIP, AuthRepository, Security (sessions/csrf/rate_limit/url_safety), Notifications и границы слоёв."""

from __future__ import annotations

import ast
import hashlib
import importlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

from krafen_app.config import Settings, load_settings
from krafen_app.core.notifications import NotificationService, mask_secret
from krafen_app.repositories.auth_repository import AuthRepository
from krafen_app.repositories.kv_repository import KVRepository
from krafen_app.security.csrf import SecurityContext, security_headers
from krafen_app.security.rate_limit import RateLimiter
from krafen_app.security.sessions import SessionManager
from krafen_app.security.url_safety import (
    check_single_external_url,
    is_allowed_proxy_img_url,
    is_safe_public_http_url,
    is_safe_push_endpoint,
)

ROOT = Path(__file__).resolve().parent.parent


def _make_request(
    *,
    method: str = "POST",
    path: str = "/api/admin",
    scheme: str = "https",
    host: str = "krafen.me",
    client_host: str = "203.0.113.10",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", host.encode("latin-1"))]
    if headers:
        for k, v in headers.items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw_headers.append((b"cookie", cookie_str.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": raw_headers,
        "client": (client_host, 12345),
        "server": (host, 443 if scheme == "https" else 80),
    }
    return Request(scope)


class P1SecuritySliceTests(unittest.TestCase):
    def test_auth_repository_kv_tokens_revoked_and_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Подготовка legacy tokens.json для проверки миграции
            (tmp_path / "tokens.json").write_text(json.dumps({"spotify_refresh_token": "legacy_tok"}), encoding="utf-8")

            kv_repo = KVRepository(tmp_path / "auth.db")
            kv_repo.init_schema_and_migrate(tmp_path, now=1000)
            repo = AuthRepository(tmp_path / "auth.db")
            repo.init_schema(now=1000)

            self.assertEqual(kv_repo.read_tokens(), {"spotify_refresh_token": "legacy_tok"})
            kv_repo.write_tokens({"spotify_refresh_token": "new_tok"})
            self.assertEqual(kv_repo.read_tokens(), {"spotify_refresh_token": "new_tok"})

            sec1 = kv_repo.get_or_create_session_secret()
            self.assertGreaterEqual(len(sec1), 32)
            self.assertEqual(kv_repo.get_or_create_session_secret(), sec1)

            # Отозванные сессии: активные загружаются, истёкшие удаляются
            repo.save_revoked_session("nonce_expired", expires_at=900, now=1000)
            repo.save_revoked_session("nonce_active", expires_at=2000, now=1000)
            self.assertEqual(repo.load_active_revoked_sessions(1000), {"nonce_active": 2000})

            # Web Push подписки (без возврата sqlite3.Row)
            ok, chans = repo.subscribe_push("https://fcm.googleapis.com/fcm/send/ep1", "p256", "auth1", "krafen")
            self.assertTrue(ok)
            self.assertEqual(chans, ["krafen"])
            ok2, chans2 = repo.subscribe_push("https://fcm.googleapis.com/fcm/send/ep1", "p256", "auth1", "danonsha")
            self.assertTrue(ok2)
            self.assertEqual(chans2, ["krafen", "danonsha"])
            self.assertEqual(repo.count_push_subscriptions(), 1)

            listed = repo.list_push_subscriptions()
            self.assertEqual(len(listed), 1)
            self.assertIsInstance(listed[0], dict)
            self.assertNotIsInstance(listed[0], sqlite3.Row)
            self.assertEqual(listed[0]["channels"], ["krafen", "danonsha"])

            repo.unsubscribe_push("https://fcm.googleapis.com/fcm/send/ep1", "krafen")
            self.assertEqual(repo.get_push_subscription_channels("https://fcm.googleapis.com/fcm/send/ep1"), ["danonsha"])
            repo.unsubscribe_push("https://fcm.googleapis.com/fcm/send/ep1", "danonsha")
            self.assertIsNone(repo.get_push_subscription_channels("https://fcm.googleapis.com/fcm/send/ep1"))

            # Лимит подписок соблюдается
            ok_full, _ = repo.subscribe_push(
                "https://fcm.googleapis.com/fcm/send/ep2", "p", "a", "krafen", max_subscriptions=0
            )
            self.assertFalse(ok_full)

    def test_session_lifecycle_hmac_expiry_and_revocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = AuthRepository(tmp_path / "auth.db")
            repo.init_schema(now=1000)

            now_box = [1000.0]
            mgr = SessionManager(
                repo,
                secret_key_provider=lambda: "super-secret-key-32-chars-minimum",
                profile_passwords_provider=lambda: {"krafen": "passA", "danonsha": "passB"},
                admin_password_provider=lambda: "passA",
                session_ttl_seconds=3600,
                session_renew_after_seconds=600,
                now_fn=lambda: now_box[0],
            )

            # Совместимость алгоритма ключа HMAC
            pwd_fp_a = hashlib.sha256(b"passA").hexdigest()
            self.assertEqual(mgr.hmac_key("krafen"), f"super-secret-key-32-chars-minimum:{pwd_fp_a}".encode("utf-8"))
            pwd_fp_b = hashlib.sha256(b"passB").hexdigest()
            self.assertEqual(
                mgr.hmac_key("danonsha"),
                f"super-secret-key-32-chars-minimum:danonsha:{pwd_fp_b}".encode("utf-8"),
            )

            tok_k = mgr.create_session("krafen")
            self.assertTrue(mgr.verify_session(tok_k, "krafen"))
            self.assertFalse(mgr.verify_session(tok_k, "danonsha"))

            # Подделка подписи отклоняется
            payload, sig = tok_k.split(".", 1)
            bad_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
            self.assertFalse(mgr.verify_session(f"{payload}.{bad_sig}", "krafen"))

            # Скользящее продление
            self.assertFalse(mgr.session_needs_renewal(tok_k, "krafen"))
            now_box[0] = 1700.0
            self.assertTrue(mgr.session_needs_renewal(tok_k, "krafen"))

            # Отзыв сохраняется в БД и переживает сброс кэша
            mgr.revoke_session(tok_k, "krafen")
            self.assertFalse(mgr.verify_session(tok_k, "krafen"))
            mgr.reset_revoked_cache()
            self.assertFalse(mgr.verify_session(tok_k, "krafen"))

            # Истечение срока действия
            tok_d = mgr.create_session("danonsha")
            self.assertTrue(mgr.verify_session(tok_d, "danonsha"))
            now_box[0] += 4000.0
            self.assertFalse(mgr.verify_session(tok_d, "danonsha"))

            # Проверка HTTP require_admin
            req_unauth = _make_request(cookies={"kf_admin_session": tok_k})
            with self.assertRaises(HTTPException) as ctx:
                mgr.require_admin(req_unauth, "krafen")
            self.assertEqual(ctx.exception.status_code, 401)

    def test_csrf_origin_proxy_ip_and_cookie_attributes(self) -> None:
        base = load_settings(ROOT)
        cfg_box = [
            Settings(
                **{
                    **base.__dict__,
                    "public_origin": "https://krafen.me",
                    "secure_cookies_mode": "auto",
                    "trust_proxy_mode": "auto",
                    "allow_e2b_preview": False,
                }
            )
        ]
        sec = SecurityContext(lambda: cfg_box[0])

        # Валидный same-origin запрос проходит
        ok_req = _make_request(
            client_host="104.16.0.10",  # Cloudflare CIDR
            headers={
                "origin": "https://krafen.me",
                "sec-fetch-site": "same-origin",
                "cf-connecting-ip": "198.51.100.77",
                "x-forwarded-proto": "https",
            },
        )
        sec.require_same_origin(ok_req)
        self.assertEqual(sec.client_ip(ok_req), "198.51.100.77")

        cookie = sec.cookie_header(ok_req, "kf_admin_session", "tok", 3600)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Path=/", cookie)
        self.assertIn("Max-Age=3600", cookie)
        self.assertIn("Secure", cookie)

        # Недоверенный публичный peer (не private и не Cloudflare) не может подменить X-Forwarded-For
        untrusted_req = _make_request(
            client_host="8.8.8.8",
            headers={"x-forwarded-for": "1.2.3.4", "x-forwarded-proto": "https"},
            scheme="http",
        )
        self.assertEqual(sec.client_ip(untrusted_req), "8.8.8.8")
        self.assertFalse(sec.is_https_request(untrusted_req))

        # CSRF блокировки
        for bad_headers in (
            {"origin": "https://krafen.me", "sec-fetch-site": "cross-site"},
            {"origin": "null", "sec-fetch-site": "same-origin"},
            {"origin": "https://evil.example", "sec-fetch-site": "same-origin"},
            {},
        ):
            with self.assertRaises(HTTPException) as ctx:
                sec.require_same_origin(_make_request(headers=bad_headers))
            self.assertEqual(ctx.exception.status_code, 403)

        hdrs = security_headers("nonce123", is_https=True, allow_frame=False)
        self.assertIn("'nonce-nonce123'", hdrs["Content-Security-Policy"])
        self.assertEqual(hdrs["X-Frame-Options"], "SAMEORIGIN")
        self.assertIn("Strict-Transport-Security", hdrs)

    def test_rate_limiter_and_failed_login_guard(self) -> None:
        now_box = [100.0]
        rl = RateLimiter(now_fn=lambda: now_box[0])
        for _ in range(3):
            rl.check("1.2.3.4", "api_test", limit=3, period=60)
        with self.assertRaises(HTTPException) as ctx:
            rl.check("1.2.3.4", "api_test", limit=3, period=60)
        self.assertEqual(ctx.exception.status_code, 429)

        # После истечения окна снова разрешает
        now_box[0] = 161.0
        rl.check("1.2.3.4", "api_test", limit=3, period=60)

        # Блокировка подбора пароля только по (profile, ip)
        for _ in range(8):
            rl.record_failed_login("5.6.7.8", "krafen")
        with self.assertRaises(HTTPException) as ctx2:
            rl.check_failed_login("5.6.7.8", "krafen")
        self.assertEqual(ctx2.exception.status_code, 429)
        rl.check_failed_login("9.9.9.9", "krafen")  # другой IP не заблокирован
        rl.check_failed_login("5.6.7.8", "danonsha")  # другой профиль не заблокирован

    def test_url_safety_ssrf_and_redirect_blocking(self) -> None:
        for bad in (
            "http://93.184.216.34/a.png",
            "https://127.0.0.1/a.png",
            "https://localhost/a.png",
            "https://10.0.0.5/a.png",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/a.png",
            "https://printer.local/a.png",
            "javascript:alert(1)",
        ):
            self.assertIsNone(is_safe_public_http_url(bad), f"Expected blocked: {bad}")

        self.assertEqual(is_safe_public_http_url("https://93.184.216.34/pic.png"), "https://93.184.216.34/pic.png")

        # Небезопасный DNS-результат (приватный IP) блокируется
        with patch("krafen_app.security.url_safety.socket.getaddrinfo") as mock_dns:
            mock_dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
            self.assertIsNone(is_safe_public_http_url("https://rebind.example/pic.png"))
            self.assertIsNone(is_safe_push_endpoint("https://fcm.googleapis.com/fcm/send/tok"))

        # Разрешённый публичный DNS-результат
        with patch("krafen_app.security.url_safety.socket.getaddrinfo") as mock_dns:
            mock_dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.74.14", 443))]
            self.assertEqual(
                is_safe_push_endpoint("https://fcm.googleapis.com/fcm/send/tok"),
                "https://fcm.googleapis.com/fcm/send/tok",
            )
            self.assertIsNone(is_safe_push_endpoint("https://fcm.googleapis.com:8443/fcm/send/tok"))
            self.assertIsNone(is_safe_push_endpoint("https://evil.example/push"))

            # Блокировка SSRF через редирект 302 -> приватный узел
            class _FakeSession:
                def head(self, url, **kwargs):
                    return SimpleNamespace(status_code=302, headers={"location": "https://127.0.0.1/admin"}, close=lambda: None)

                def get(self, url, **kwargs):
                    raise AssertionError("GET should not be reached")

                def close(self):
                    pass

            res = check_single_external_url("https://example.org/cover.jpg", session_factory=_FakeSession)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 302)

        self.assertTrue(is_allowed_proxy_img_url("https://image.tmdb.org/t/p/w342/abc.jpg"))
        self.assertFalse(is_allowed_proxy_img_url("https://evil.example/abc.jpg"))

    def test_push_dns_mixed_and_unavailable(self):
        endpoint = "https://fcm.googleapis.com/fcm/send/test"
        with patch("krafen_app.security.url_safety.socket.getaddrinfo") as dns:
            dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                                for ip in ("142.250.74.14", "127.0.0.1")]
            self.assertIsNone(is_safe_push_endpoint(endpoint))
            dns.side_effect = socket.gaierror()
            self.assertIsNone(is_safe_push_endpoint(endpoint))

    def test_notifications_mock_alerts_cooldown_5xx_and_secret_masking(self) -> None:
        sent_calls: list[tuple[str, str, str]] = []
        now_box = [1000.0]

        def fake_sender(tok: str, cid: str, msg: str) -> tuple[bool, str]:
            sent_calls.append((tok, cid, msg))
            return True, f"sent_with_{tok}"

        svc = NotificationService(
            token_provider=lambda: "bot-secret-token-xyz",
            chat_id_provider=lambda: "-100123456",
            sender=fake_sender,
            now_fn=lambda: now_box[0],
        )
        ok, detail = svc.send_message("Привет")
        self.assertTrue(ok)
        self.assertNotIn("bot-secret-token-xyz", detail)
        self.assertIn("***", detail)
        self.assertEqual(len(sent_calls), 1)

        # Cooldown
        self.assertTrue(svc.maybe_send_alert("disk", "Low disk", cooldown_s=60.0, async_send=False))
        self.assertFalse(svc.maybe_send_alert("disk", "Low disk again", cooldown_s=60.0, async_send=False))
        now_box[0] = 1061.0
        self.assertTrue(svc.maybe_send_alert("disk", "Low disk 2", cooldown_s=60.0, async_send=False))

        # 5xx burst (4 раза -> False, 5-й раз -> True)
        for _ in range(4):
            self.assertFalse(svc.record_5xx(502, "/api/vods", async_send=False))
        self.assertTrue(svc.record_5xx(502, "/api/vods", async_send=False))

        self.assertEqual(mask_secret("err tok=abc123", "abc123"), "err tok=***")

    def test_backup_zip_includes_krafen_app_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["DATA_DIR"] = str(Path(tmp) / "data")
            env["RECORD_DIR"] = str(Path(tmp) / "vods")
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["TWITCH_PUSH_POLL"] = "0"
            env["GDRIVE_FOLDER_ID"] = ""
            env["IPINFO_TOKEN"] = ""
            env["TELEGRAM_BOT_TOKEN"] = ""

            script = """
import io, json, zipfile
import server

server.init_storage(force=True)
raw = server._build_full_server_backup_zip()
with zipfile.ZipFile(io.BytesIO(raw)) as zf:
    names = zf.namelist()
print(json.dumps(names))
"""
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            names = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertIn("krafen_app/config.py", names)
            self.assertTrue(any(n.startswith("krafen_app/repositories/") for n in names))
            self.assertTrue(any(n.startswith("krafen_app/services/") for n in names))
            self.assertTrue(any(n.startswith("krafen_app/routes/") for n in names))
            self.assertTrue(any(n.startswith("krafen_app/security/") for n in names))
            self.assertTrue(any(n.startswith("krafen_app/core/") for n in names))
            self.assertNotIn(".env", names)
            self.assertNotIn("data/auth.db", names)

    def test_krafen_app_layer_boundaries_and_no_cycles(self) -> None:
        pkg_root = ROOT / "krafen_app"
        for py_file in sorted(pkg_root.rglob("*.py")):
            rel = py_file.relative_to(ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)

            self.assertNotIn("server", imports, f"{rel} must not import server")

            if "/repositories/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("fastapi"), f"{rel} must not import fastapi ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.services"), f"{rel} must not import services ({mod})")
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel} must not import routes ({mod})")

            if "/security/" in rel or "/core/" in rel:
                for mod in imports:
                    self.assertFalse(mod.startswith("krafen_app.routes"), f"{rel} must not import routes ({mod})")
                    self.assertNotIn("admin", mod.lower(), f"{rel} must not import admin ({mod})")

            mod_name = rel[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            importlib.import_module(mod_name)


if __name__ == "__main__":
    unittest.main()
