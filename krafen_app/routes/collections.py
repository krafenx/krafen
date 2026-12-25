"""HTTP-маршруты чтения и сохранения коллекций (`/api/{name}`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from krafen_app.services.collections_service import CollectionsService, InvalidCollection


def create_collections_router(
    service: CollectionsService,
    *,
    list_specs: dict[str, dict[str, Any]],
    request_profile: Callable[[Request], str],
    require_same_origin: Callable[[Request], None],
    require_admin: Callable[[Request, str], None],
    rate_limit: Callable[[Request, str, int, int], None],
    log_admin_event: Callable[[Request, str, str, str], None],
    json_response: Callable[[Any, int], JSONResponse],
) -> APIRouter:
    """Создаёт APIRouter для GET/PUT эндпоинтов коллекций без импорта server.py."""
    router = APIRouter()

    for name in list_specs:

        def _make_get(col_name: str):
            def endpoint(request: Request) -> JSONResponse:
                try:
                    profile = request_profile(request)
                    state = service.read_list(col_name, owner=profile)
                    response = json_response(
                        {"items": state["items"], "revision": state["revision"], "profile": profile},
                        200,
                    )
                except Exception:
                    response = json_response({"error": "storage_error", "items": [], "revision": 0}, 500)
                # JSON нужен для рендеринга страниц, но не является поисковой страницей.
                response.headers["X-Robots-Tag"] = "noindex"
                return response

            endpoint.__name__ = f"get_{col_name}"
            return endpoint

        def _make_put(col_name: str):
            def endpoint(request: Request, body: dict[str, Any]) -> JSONResponse:
                require_same_origin(request)
                profile = request_profile(request)
                require_admin(request, profile)
                rate_limit(request, f"write_{col_name}", 60, 60)
                try:
                    revision = int(body.get("revision"))
                except Exception:
                    revision = -1
                if revision < 0:
                    state = service.read_list(col_name, use_cache=False, owner=profile)
                    return json_response(
                        {"error": "revision_required", "items": state["items"], "revision": state["revision"]},
                        409,
                    )

                raw_items = body.get("items")
                # Некорректный items не должен молча затирать коллекцию: пустой список — это
                # осознанное удаление всех записей, а строка/объект/null — ошибка клиента.
                if not isinstance(raw_items, list):
                    state = service.read_list(col_name, use_cache=False, owner=profile)
                    return json_response(
                        {"error": "items_required", "items": state["items"], "revision": state["revision"]},
                        400,
                    )

                try:
                    ok, next_state = service.save_raw_list(col_name, revision, raw_items, owner=profile)
                except InvalidCollection as error:
                    return json_response(error.payload, 422)
                if not ok:
                    return json_response(
                        {
                            "error": "revision_conflict",
                            "items": next_state["items"],
                            "revision": next_state["revision"],
                        },
                        409,
                    )
                log_admin_event(
                    request,
                    f"save_{col_name}",
                    "ok",
                    f"items={len(next_state['items'])}, rev={next_state['revision']}, {profile}",
                )
                return json_response({"ok": True, "items": next_state["items"], "revision": next_state["revision"]}, 200)

            endpoint.__name__ = f"put_{col_name}"
            return endpoint

        router.add_api_route(f"/api/{name}", _make_get(name), methods=["GET"])
        router.add_api_route(f"/api/{name}", _make_put(name), methods=["PUT"])

    return router
