"""HTTP-слой телеметрии, аналитических маршрутов и /api/wrapped."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from krafen_app.core.member_metrics import member_metrics
from krafen_app.services.analytics_service import AnalyticsService


def extract_response_bytes(response: Any) -> int:
    """Вычисляет объём HTTP-ответа для телеметрии без чтения потокового VOD-тела."""
    if isinstance(response, StreamingResponse):
        return 0
    headers = getattr(response, "headers", None)
    if headers is not None:
        cl_hdr = headers.get("content-length")
        if cl_hdr and str(cl_hdr).isdigit():
            return int(cl_hdr)
    body = getattr(response, "body", b"") or b""
    return len(body)


def external_provider_for_request(request: Request) -> str | None:
    path = request.url.path
    exact = {
        "/api/spotify": "spotify",
        "/api/lastfm": "lastfm",
        "/api/listenbrainz": "listenbrainz",
        "/api/twitch": "twitch",
        "/api/discord": "discord",
        "/api/game-search": "igdb",
        "/api/kino/search": "tmdb",
    }
    if path in exact:
        return exact[path]
    if path == "/api/search":
        return "shikimori" if request.query_params.get("type") == "anime" else "tmdb"
    if path.startswith("/api/music-cover/"):
        return "music_cover"
    if path.startswith("/api/music-art/"):
        return "music_art"
    return None


def handle_http_telemetry(
    request: Request,
    response: Any,
    latency_ms: float,
    analytics_service: AnalyticsService,
) -> None:
    """Передаёт HTTP-метрики ответа в сервис аналитики без падения запроса."""
    with contextlib.suppress(Exception):
        status_code = int(getattr(response, "status_code", 200) or 200)
        provider = external_provider_for_request(request)
        if provider:
            member_metrics.record_provider(provider, latency_ms, status_code)
        resp_len = extract_response_bytes(response)
        analytics_service.record_request_telemetry(request, status_code, latency_ms, resp_len)


def create_analytics_router(
    analytics_service: AnalyticsService,
    *,
    wrapped_service: Any = None,
    request_profile: Callable[[Request], str] | None = None,
    json_response: Callable[[Any, int], JSONResponse] | None = None,
) -> APIRouter:
    """Создаёт APIRouter для аналитики и `/api/wrapped`."""
    router = APIRouter()
    router.state_analytics_service = analytics_service  # ссылка без импорта server.py

    if wrapped_service is not None and request_profile is not None and json_response is not None:

        @router.get("/api/wrapped")
        def api_wrapped(request: Request, year: str = "") -> JSONResponse:
            profile = request_profile(request)
            data = wrapped_service.get_wrapped_stats(owner=profile, target_year=year)
            return json_response(data, 200)

    return router
