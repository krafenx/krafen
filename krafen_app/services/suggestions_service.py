"""Сервис пользовательских предложений (предложка фильмов, сериалов, аниме и игр)."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from krafen_app.config import LIST_SPECS, VALID_TYPES
from krafen_app.repositories.suggestions_repository import SuggestionsRepository
from krafen_app.security.url_safety import clean_url, text
from krafen_app.services.collections_service import (
    CollectionsService,
    InvalidCollection,
    same_media,
    safe_int,
)


class SuggestionsService:
    """Управляет созданием, просмотром и модерацией предложений зрителей."""

    def __init__(
        self,
        repository: SuggestionsRepository,
        *,
        collections_service: CollectionsService,
        maybe_send_tg_alert_fn: Callable[..., bool] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._repo = repository
        self._collections = collections_service
        self._maybe_send_tg_alert_fn = maybe_send_tg_alert_fn
        self._now_fn = now_fn

    def list_pending(self, *, limit: int = 60) -> list[dict[str, Any]]:
        """Возвращает ожидающие предложения для админ-панели."""
        return self._repo.list_pending(limit=limit)

    def create_public_suggestion(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Валидирует и сохраняет публичное предложение со стрима/сайта."""
        raw_kind = text(body.get("kind"), 24).lower()
        if raw_kind and raw_kind not in {"movie", "game", "other"}:
            return 400, {"error": "invalid_kind"}
        kind = raw_kind or "other"
        title = text(body.get("title"), 180)
        if len(title) < 2:
            return 400, {"error": "title_too_short"}
        raw_mt = re.sub(r"[^a-zа-яё0-9 _/-]", "", text(body.get("media_type"), 32).lower()).strip()
        if kind == "game":
            media_type = "game"
        elif kind == "movie":
            media_type = raw_mt if raw_mt in {"movie", "series", "anime"} else "movie"
        else:
            media_type = raw_mt or "other"
        title_ru = text(body.get("title_ru"), 180)
        year = text(body.get("year"), 16) or "-"
        ext_id = text(body.get("ext_id"), 64)
        image = clean_url(body.get("image")) or ""
        raw_link = text(body.get("link"), 500)
        link = ""
        if raw_link:
            parsed_link = urlsplit(raw_link)
            if (
                parsed_link.scheme not in {"http", "https"}
                or not parsed_link.netloc
                or any(ch in raw_link for ch in ("\r", "\n", "\t", " ", "<", ">", '"', "'"))
            ):
                return 400, {"error": "invalid_link"}
            link = raw_link
        note = text(body.get("note"), 260)
        author = text(body.get("author"), 48) or "аноним"
        now_i = int(self._now_fn())

        self._repo.create(
            kind=kind,
            ext_id=ext_id,
            title=title,
            title_ru=title_ru,
            year=year,
            media_type=media_type,
            image=image,
            note=note,
            author=author,
            link=link,
            created_at=now_i,
        )
        if self._maybe_send_tg_alert_fn is not None:
            self._maybe_send_tg_alert_fn(
                "new_suggestion",
                f"[krafen.me] Новая предложка ({media_type}): {title}"
                + (f" ({year})" if year and year != "-" else "")
                + f" от {author}"
                + (f"\nСсылка: {link}" if link else "")
                + (f"\nКоммент: {note}" if note else ""),
                cooldown_s=60.0,
            )
        return 200, {"ok": True}

    def resolve_suggestion(
        self,
        body: dict[str, Any],
        *,
        owner: str,
    ) -> tuple[int, dict[str, Any], str]:
        """Одобряет или отклоняет предложение и при принятии добавляет запись в коллекцию."""
        sug_id = safe_int(body.get("id"), 0)
        action = text(body.get("action"), 16).lower()
        if sug_id <= 0 or action not in {"accept", "reject"}:
            return 400, {"error": "invalid_request"}, ""

        new_status = "accepted" if action == "accept" else "rejected"
        sug = self._repo.get_by_id(sug_id)
        if sug is None:
            return 404, {"error": "not_found"}, ""
        target = "gamelist" if sug["kind"] == "game" else "watchlist"
        add = action == "accept" and sug["kind"] in {"game", "movie"}

        def prepare(items):
            now_ms = int(self._now_fn() * 1000)
            raw = {
                "id": sug.get("ext_id") or f"sug_{sug_id}_{now_ms}",
                "title": sug["title"], "titleRu": sug.get("title_ru"),
                "year": sug.get("year") or "-",
                "type": sug.get("media_type") if sug.get("media_type") in VALID_TYPES else "movie",
                "status": "wishlist" if target == "gamelist" else "planned",
                "cover": sug.get("image"), "poster": sug.get("image"),
                "review": f"Предложено: {sug.get('author') or 'зритель'}. {sug.get('note') or ''}".strip(),
                "addedAt": now_ms, "updatedAt": now_ms,
            }
            item, = self._collections.normalize_items(target, [raw])
            if any(same_media(item, old) for old in items):
                return None
            if len(items) >= LIST_SPECS[target]["max_items"]:
                raise InvalidCollection("capacity")
            return item

        try:
            resolved = self._repo.resolve(
                sug_id, new_status, owner=owner, collection=target, prepare=prepare if add else None,
            )
        except InvalidCollection as exc:
            return 422, exc.payload, ""
        if not resolved:
            return 409, {"error": "already_resolved"}, ""
        if add:
            self._collections.invalidate_cache(owner)
        detail = f"#{sug_id} {action}: {sug.get('title')}"
        return 200, {"ok": True}, detail
