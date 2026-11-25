"""HTTP-маршруты потокового воспроизведения VOD."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from krafen_app.services.vod_assets_service import VodAssetError, VodAssetsService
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
    vod_assets_service: VodAssetsService | None = None,
    rate_limit: Callable[[Request, str, int, int], None] | None = None,
    json_response: Callable[..., JSONResponse],
) -> APIRouter:
    """Создаёт APIRouter для потоковой передачи, чатов и транскриптов VOD."""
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

    if vod_assets_service is not None:

        @router.get("/api/vods/{vod_id}/chat")
        def vod_chat(vod_id: str, request: Request) -> Response:
            if rate_limit is not None:
                rate_limit(request, "vod_chat", 60, 60)
            res = vod_assets_service.get_chat_asset(vod_id)
            if isinstance(res, VodAssetError):
                return json_response({"error": res.error}, res.status_code)
            if res.file_path is not None:
                return FileResponse(res.file_path, media_type=res.media_type, headers=res.headers)
            return Response(content=res.raw_bytes or b"", media_type=res.media_type, headers=res.headers)

        @router.get("/api/vods/{vod_id}/transcript")
        def vod_transcript(vod_id: str, request: Request, format: str = "json") -> Response:
            if rate_limit is not None:
                rate_limit(request, "vod_transcript", 60, 60)
            res = vod_assets_service.get_transcript_asset(vod_id, output_format=format)
            if isinstance(res, VodAssetError):
                return json_response({"error": res.error}, res.status_code)
            if res.is_vtt:
                return Response(content=res.raw_vtt_bytes or b"", media_type="text/vtt; charset=utf-8")
            return json_response({"cues": res.cues or []})

    return router
