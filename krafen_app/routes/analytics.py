"""HTTP-слой телеметрии и аналитических маршрутов."""

from __future__ import annotations

import contextlib
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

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


def handle_http_telemetry(
    request: Request,
    response: Any,
    latency_ms: float,
    analytics_service: AnalyticsService,
) -> None:
    """Передаёт HTTP-метрики ответа в сервис аналитики без падения запроса."""
    with contextlib.suppress(Exception):
        status_code = int(getattr(response, "status_code", 200) or 200)
        resp_len = extract_response_bytes(response)
        analytics_service.record_request_telemetry(request, status_code, latency_ms, resp_len)


def create_analytics_router(analytics_service: AnalyticsService) -> APIRouter:
    """Создаёт APIRouter для аналитических маршрутов (расширяется в Срезе 4 для admin/overview)."""
    router = APIRouter()
    router.state_analytics_service = analytics_service  # ссылка без импорта server.py
    return router
