"""HTTP-маршруты потокового воспроизведения, чатов, транскриптов и миниатюр VOD."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from krafen_app.services.vod_assets_service import VodAssetError, VodAssetsService
from krafen_app.services.vod_stream_service import VodStreamError, VodStreamPlan, VodStreamService
from krafen_app.services.vod_thumbnail_service import VodThumbError, VodThumbnailService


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
    vod_thumbnail_service: VodThumbnailService | None = None,
    rate_limit: Callable[[Request, str, int, int], None] | None = None,
    require_same_origin: Callable[[Request], None] | None = None,
    require_admin: Callable[[Request, str], Any] | None = None,
    default_profile: str = "krafen",
    json_response: Callable[..., JSONResponse],
) -> APIRouter:
    """Создаёт APIRouter для потоковой передачи, чатов, транскриптов и миниатюр VOD."""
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

    if vod_thumbnail_service is not None:

        @router.get("/api/vods/{vod_id}/thumb")
        async def vod_thumb(vod_id: str) -> Response:
            res = await asyncio.to_thread(vod_thumbnail_service.get_thumbnail, vod_id)
            if isinstance(res, VodThumbError):
                return json_response({"error": res.error}, res.status_code)
            return FileResponse(res.file_path, media_type=res.media_type, headers=res.headers)

        @router.post("/api/vods/{vod_id}/thumb")
        async def cache_client_vod_thumb(vod_id: str, request: Request) -> JSONResponse:
            if require_same_origin is not None:
                require_same_origin(request)
            if require_admin is not None:
                require_admin(request, default_profile)
            if rate_limit is not None:
                rate_limit(request, "vod_thumb_cache", 24, 60)

            force_override = (request.query_params.get("force") or "").strip() == "1"
            exists_target, already_cached = await asyncio.to_thread(
                vod_thumbnail_service.has_existing_upload_target, vod_id
            )
            if not exists_target:
                return json_response({"error": "not found"}, 404)
            if already_cached and not force_override:
                return json_response({"cached": True, "already": True})

            raw = await request.body()
            status, payload = await asyncio.to_thread(
                vod_thumbnail_service.save_uploaded_thumbnail,
                vod_id,
                raw,
                force_override=force_override,
            )
            return json_response(payload, status)

    return router
