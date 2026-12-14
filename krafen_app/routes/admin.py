"""HTTP-маршруты административной панели, предложки, импорта и резервного копирования."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool

from krafen_app.config import DEFAULT_PROFILE, MSK_TZ, PROFILES, profile_spec
from krafen_app.security.sessions import constant_time_equal
from krafen_app.security.url_safety import text
from krafen_app.services.admin_service import AdminService, AuthTokensPort
from krafen_app.services.backup_service import BackupBuildError, BackupService
from krafen_app.services.list_import_service import ListImportService
from krafen_app.services.suggestions_service import SuggestionsService


class SpotifyPlaybackSetting(BaseModel):
    enabled: StrictBool


def create_admin_router(
    admin_service: AdminService,
    backup_service: BackupService,
    *,
    suggestions_service: SuggestionsService,
    list_import_service: ListImportService,
    auth_repo: AuthTokensPort,
    request_profile: Callable[[Request], str],
    require_same_origin: Callable[[Request], None],
    require_admin: Callable[[Request, str], None],
    verify_session: Callable[[str | None, str], bool],
    create_session: Callable[[str], str],
    revoke_session: Callable[[str | None, str], None],
    cookie_header: Callable[[Request, str, str, int], str],
    rate_limit: Callable[[Request, str, int, int], None],
    check_failed_login_guard: Callable[[Request, str], None],
    record_failed_login: Callable[[Request, str], None],
    log_admin_event: Callable[[Request | None, str, str, str], None],
    json_response: Callable[[Any, int], JSONResponse],
    profile_passwords_provider: Callable[[], dict[str, str]],
    session_ttl_provider: Callable[[], int],
    server_started_at: float,
    perform_update_fn: Callable[..., dict[str, Any]],
    reexec_fn: Callable[[], None],
) -> APIRouter:
    """Создаёт тонкий APIRouter для административных операций и предложки."""
    router = APIRouter()

    @router.get("/api/admin")
    def admin_check(request: Request) -> JSONResponse:
        tokens = auth_repo.read_tokens()
        profile = request_profile(request)
        cookie_name = profile_spec(profile)["cookie"]
        passwords = profile_passwords_provider()
        return json_response(
            {
                "ok": verify_session(request.cookies.get(cookie_name), profile),
                "profile": profile,
                "configured": bool(passwords.get(profile)),
                "spotifyConnected": bool(tokens.get("spotify_refresh_token")),
            },
            200,
        )

    @router.delete("/api/admin")
    def admin_logout(request: Request) -> JSONResponse:
        require_same_origin(request)
        profile = request_profile(request)
        cookie_name = profile_spec(profile)["cookie"]
        token = request.cookies.get(cookie_name)
        was_admin = verify_session(token, profile)
        revoke_session(token, profile)
        if was_admin:
            log_admin_event(request, "logout", "ok", f"Выход из админ-сессии ({profile})")
        response = json_response({"ok": True}, 200)
        response.headers["Set-Cookie"] = cookie_header(request, cookie_name, "", 0)
        return response

    @router.post("/api/admin")
    def admin_login(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        login_value = str(body.get("login") or "").strip().lower()
        profile = login_value if login_value in PROFILES else DEFAULT_PROFILE
        password = profile_passwords_provider().get(profile, "")
        cookie_name = profile_spec(profile)["cookie"]
        rate_limit(request, f"admin_login_{profile}", 10, 60)
        check_failed_login_guard(request, profile)
        if not password:
            return json_response({"error": "admin_password_missing", "profile": profile}, 503)
        if not constant_time_equal(text(body.get("password"), 512), password):
            record_failed_login(request, profile)
            log_admin_event(request, "login", "denied", f"Неверный пароль ({profile})")
            return json_response({"error": "invalid_password", "profile": profile}, 401)
        log_admin_event(request, "login", "ok", f"Успешный вход в админ-панель ({profile})")
        response = json_response({"ok": True, "profile": profile}, 200)
        response.headers["Set-Cookie"] = cookie_header(
            request, cookie_name, create_session(profile), session_ttl_provider()
        )
        return response

    @router.post("/api/admin/update")
    def admin_trigger_update(request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_update", 6, 60)
        result = perform_update_fn(force=True, allow_zip_fallback_on_api_error=True)
        status = 200 if result.get("ok") else 502
        log_admin_event(
            request,
            "github_update",
            "ok" if result.get("ok") else "error",
            f"updated={result.get('updated_files', 0)}, sha={str(result.get('sha') or '')[:8]}",
        )
        if result.get("ok") and result.get("server_changed"):
            threading.Timer(1.0, reexec_fn).start()
        return json_response(result, status)

    @router.get("/api/admin/overview")
    def admin_overview(request: Request, days: int = 14) -> JSONResponse:
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_overview", 120, 60)
        payload = admin_service.get_overview(
            owner=DEFAULT_PROFILE,
            span_days=days,
            server_started_at=server_started_at,
        )
        return json_response(payload, 200)

    @router.post("/api/admin/vods/sync")
    def admin_sync_vods(request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_vod_sync", 12, 60)
        status, body, count = admin_service.sync_vods()
        if status == 200:
            log_admin_event(request, "vod_sync", "ok", f"Синхронизировано записей: {count}")
        return json_response(body, status)

    @router.post("/api/admin/vods/override")
    def admin_vod_override(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_vod_override", 60, 60)
        status, resp_body, detail = admin_service.override_vod(body)
        if status == 200:
            log_admin_event(request, "vod_override", "ok", detail)
        return json_response(resp_body, status)

    @router.post("/api/admin/vods/reset-thumb")
    def admin_vod_reset_thumb(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_reset_thumb", 30, 60)
        status, resp_body, detail = admin_service.reset_vod_thumbs(body.get("vod_id"))
        if status == 200:
            log_admin_event(request, "reset_thumb", "ok", detail)
        return json_response(resp_body, status)

    @router.post("/api/admin/cache/clear")
    def admin_clear_cache(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_cache_clear", 20, 60)
        res = admin_service.clear_cache(body.get("target"))
        log_admin_event(
            request,
            "cache_clear",
            "ok",
            f"target={res['target']}, removed={res['removed']}, bytes={res['freed_bytes']}",
        )
        return json_response(res, 200)

    @router.post("/api/admin/alerts/test")
    def admin_test_tg_alert(request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_alert_test", 10, 60)
        status, resp_body, detail = admin_service.test_telegram_alert()
        if status != 400:
            log_admin_event(
                request,
                "tg_alert_test",
                "ok" if status == 200 else "error",
                f"Результат: {detail}",
            )
        return json_response(resp_body, status)

    @router.post("/api/admin/links/check")
    def admin_check_links(request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_links_check", 6, 60)
        res = admin_service.check_all_links()
        log_admin_event(
            request,
            "links_check",
            "ok",
            f"Проверено URL: {res['unique_urls']}, проблемных: {res['broken_count']}",
        )
        return json_response(res, 200)

    @router.post("/api/admin/backup/telegram")
    def admin_backup_telegram(request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_tg_backup", 6, 60)
        ok, detail = backup_service.send_telegram_backup_zip()
        log_admin_event(request, "tg_backup", "ok" if ok else "error", f"Принудительно: {detail}")
        if not ok:
            status = 400 if detail == "telegram_not_configured" else 502
            return json_response({"ok": False, "error": detail}, status)
        return json_response({"ok": True, "filename": detail}, 200)

    @router.get("/api/admin/backup/zip")
    def admin_download_backup_zip(request: Request) -> Response:
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_backup_zip", 10, 60)
        try:
            zip_bytes = backup_service.build_full_server_backup_zip()
        except BackupBuildError as exc:
            log_admin_event(request, "backup_export_zip", "error", str(exc))
            return json_response({"ok": False, "error": str(exc)}, 500)
        stamp = datetime.now(MSK_TZ).strftime("%Y-%m-%d_%H-%M")
        fname = f"krafen-server-backup-{stamp}-msk.zip"
        log_admin_event(request, "backup_export_zip", "ok", f"ZIP {fname} ({len(zip_bytes)} байт)")
        return Response(
            content=zip_bytes,
            status_code=200,
            media_type="application/zip",
            headers={
                "Cache-Control": "no-store",
                "Content-Length": str(len(zip_bytes)),
                "Content-Disposition": f'attachment; filename="{fname}"',
            },
        )

    @router.post("/api/suggestions")
    def public_create_suggestion(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        rate_limit(request, "public_suggest", 5, 600)
        status, resp_body = suggestions_service.create_public_suggestion(body)
        return json_response(resp_body, status)

    @router.post("/api/admin/suggestions/resolve")
    def admin_resolve_suggestion(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_sug_resolve", 30, 60)
        owner = request_profile(request)
        status, resp_body, detail = suggestions_service.resolve_suggestion(body, owner=owner)
        if status == 200:
            log_admin_event(request, "suggestion_resolve", "ok", detail)
        return json_response(resp_body, status)

    @router.post("/api/admin/import-list")
    def admin_import_list(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_import_list", 10, 60)
        owner = request_profile(request)
        status, resp_body, detail = list_import_service.import_list(body, owner=owner)
        if status == 200:
            log_admin_event(request, "list_import", "ok", detail)
        return json_response(resp_body, status)

    @router.post("/api/admin/spotify/playback")
    def admin_spotify_playback(setting: SpotifyPlaybackSetting, request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_spotify_setting", 20, 60)
        admin_service.set_spotify_playback(setting.enabled)
        log_admin_event(request, "spotify_playback", "ok", "Включён" if setting.enabled else "Выключен")
        return json_response({"ok": True, "enabled": setting.enabled}, 200)

    @router.post("/api/admin/spotify/disconnect")
    def admin_spotify_disconnect(request: Request) -> JSONResponse:
        require_same_origin(request)
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_spotify_disc", 10, 60)
        resp_body = admin_service.disconnect_spotify()
        log_admin_event(request, "spotify_disconnect", "ok", "Отключён токен Spotify")
        return json_response(resp_body, 200)

    @router.get("/api/admin/backup")
    def admin_export_backup(request: Request) -> Response:
        profile = request_profile(request)
        require_admin(request, profile)
        rate_limit(request, "admin_backup", 15, 60)
        fname, raw = backup_service.export_collections_backup(profile)
        log_admin_event(request, "backup_export", "ok", f"Экспорт {fname} ({len(raw)} байт)")
        return Response(
            content=raw,
            status_code=200,
            media_type="application/json; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{fname}"',
            },
        )

    @router.post("/api/admin/restore")
    def admin_import_backup(request: Request, body: dict[str, Any]) -> JSONResponse:
        require_same_origin(request)
        profile = request_profile(request)
        require_admin(request, profile)
        rate_limit(request, "admin_restore", 6, 60)
        status, resp_body, summary_str = backup_service.import_collections_backup(body, profile)
        if status == 200:
            log_admin_event(request, "backup_restore", "ok", f"Восстановлено ({summary_str})")
        return json_response(resp_body, status)

    @router.get("/api/admin/logs")
    def admin_read_logs(request: Request, lines: int = 150) -> JSONResponse:
        require_admin(request, DEFAULT_PROFILE)
        rate_limit(request, "admin_logs", 60, 60)
        return json_response(admin_service.read_logs(lines), 200)

    return router
