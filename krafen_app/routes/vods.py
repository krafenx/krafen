"""HTTP-маршруты потокового воспроизведения VOD."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from krafen_app.services.vod_stream_service import VodStreamError, VodStreamPlan, VodStreamService


def vod_stream_result_to_response(
    result: VodStreamPlan | VodStreamError,
    json_response: Callable[..., JSONResponse],
) -> Response:
    """Преобразует доменный результат `VodStreamService` в HTTP `Response`/`StreamingResponse`."""
    if isinstance(result, VodStreamError):
        return json_response({"error": result.error}, result.status_code, headers=result.headers or None)
    if result.is_head or result.chunks_factory is None:
        result.close_fn()
        return Response(
            status_code=result.status_code,
            media_type=result.media_type,
            headers=result.headers,
        )
    return StreamingResponse(
        result.chunks_factory(),
        status_code=result.status_code,
        media_type=result.media_type,
        headers=result.headers,
    )


def create_vods_router(
    vod_stream_service: VodStreamService,
    *,
    json_response: Callable[..., JSONResponse],
) -> APIRouter:
    """Создаёт APIRouter для потоковой передачи `/api/vods/{vod_id}/stream`."""
    router = APIRouter()

    @router.api_route("/api/vods/{vod_id}/stream", methods=["GET", "HEAD"])
    def vod_stream(vod_id: str, request: Request) -> Response:
        range_header = (request.headers.get("range") or "").strip()
        want_download = (request.query_params.get("download") or "").strip() == "1"
        result = vod_stream_service.open_vod_stream(
            vod_id,
            method=request.method,
            range_header=range_header,
            download=want_download,
        )
        return vod_stream_result_to_response(result, json_response)

    return router
