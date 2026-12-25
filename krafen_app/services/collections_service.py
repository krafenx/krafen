"""Нормализация, кэширование и транзакционная работа с коллекциями."""

from __future__ import annotations

import threading
import time
from typing import Any

from krafen_app.config import (
    DEFAULT_PROFILE,
    ITEM_ID_PATTERN,
    LIST_SPECS,
    MAX_TAG_LEN,
    MAX_TAGS,
    MAX_WATCHLIST_RATING,
    VALID_CURRENCIES,
    VALID_GAME_STATUSES,
    VALID_SETUP_ICONS,
    VALID_SETUP_SECTIONS,
    VALID_STATUSES,
    VALID_TYPES,
    VALID_WISH_CATEGORIES,
    VALID_WISH_PRIORITIES,
    VALID_WISH_STATUSES,
    collection_key,
)
from krafen_app.repositories.collections_repository import CollectionState, CollectionsRepository
from krafen_app.security.url_safety import clean_url, text


def safe_int(value: Any, default: int = 0) -> int:
    if value is None or value == "" or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def clean_string_array(value: Any, max_items: int, max_text: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text(item, max_text) for item in value if text(item, max_text)][:max_items]


def clean_tags(value: Any, max_items: int = MAX_TAGS, max_len: int = MAX_TAG_LEN) -> list[str]:
    """Теги: обрезаем, схлопываем пробелы, убираем дубли без учёта регистра."""
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            continue
        tag = " ".join(raw.split())[:max_len].strip()
        key = tag.casefold()
        if not tag or key in seen:
            continue
        seen.add(key)
        result.append(tag)
        if len(result) >= max_items:
            break
    return result


def normalize_watchlist_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    item_id = text(item.get("id"), 120)
    title = text(item.get("title"), 180)
    item_type = text(item.get("type"), 20)
    status = text(item.get("status"), 20)
    if not ITEM_ID_PATTERN.fullmatch(item_id) or not title or item_type not in VALID_TYPES or status not in VALID_STATUSES:
        return None
    review = text(item.get("review"), 5000)
    now = int(time.time() * 1000)
    return {
        "id": item_id,
        "title": title,
        "titleRu": text(item.get("titleRu"), 180) or None,
        "year": text(item.get("year"), 24) or "-",
        "type": item_type,
        "status": status,
        "poster": clean_url(item.get("poster")),
        "rating": max(0, min(MAX_WATCHLIST_RATING, safe_int(item.get("rating"), 0))),
        "review": review,
        "tags": clean_tags(item.get("tags")),
        "favorite": bool(item.get("favorite")),
        "addedAt": safe_int(item.get("addedAt"), now) or now,
        "updatedAt": safe_int(item.get("updatedAt"), now) or now,
    }


def normalize_gamelist_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    item_id = text(item.get("id"), 120)
    title = text(item.get("title"), 180)
    status = text(item.get("status"), 20)
    try:
        rating = max(0.0, min(10.0, float(item.get("rating") or 0)))
    except Exception:
        rating = 0.0
    if not ITEM_ID_PATTERN.fullmatch(item_id) or not title or status not in VALID_GAME_STATUSES:
        return None
    now = int(time.time() * 1000)
    return {
        "id": item_id,
        "igdbId": int(item.get("igdbId")) if str(item.get("igdbId") or "").isdigit() else None,
        "title": title,
        "year": text(item.get("year"), 24) or "-",
        "status": status,
        "rating": round(rating * 10) / 10,
        "review": text(item.get("review"), 5000),
        "cover": clean_url(item.get("cover")),
        "genres": clean_string_array(item.get("genres"), 5, 32),
        "platforms": clean_string_array(item.get("platforms"), 8, 32),
        "category": max(0, safe_int(item.get("category"), 0)),
        "tags": clean_tags(item.get("tags")),
        "favorite": bool(item.get("favorite")),
        "addedAt": safe_int(item.get("addedAt"), now) or now,
        "updatedAt": safe_int(item.get("updatedAt"), now) or now,
    }


def normalize_setup_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    item_id = text(item.get("id"), 120)
    group = text(item.get("group") or item.get("section"), 20)
    category = text(item.get("category") or item.get("slot"), 80)
    name = text(item.get("name") or item.get("title"), 180)
    if not ITEM_ID_PATTERN.fullmatch(item_id) or group not in VALID_SETUP_SECTIONS or not category or not name:
        return None
    icon = text(item.get("icon"), 20) or "other"
    raw_sort = item.get("sort") if item.get("sort") is not None else item.get("order")
    try:
        sort_value = max(0, min(999, round(float(raw_sort))))
    except Exception:
        sort_value = 0
    now = int(time.time() * 1000)
    return {
        "id": item_id,
        "group": group,
        "category": category,
        "name": name,
        "icon": icon if icon in VALID_SETUP_ICONS else "other",
        "note": text(item.get("note"), 300) or "",
        "link": clean_url(item.get("link")) or "",
        "sort": sort_value,
        "addedAt": safe_int(item.get("addedAt"), now) or now,
        "updatedAt": safe_int(item.get("updatedAt"), now) or now,
    }


def normalize_wishlist_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    item_id = text(item.get("id"), 120)
    title = text(item.get("title"), 180)
    category = text(item.get("category"), 20)
    status = text(item.get("status"), 20)
    if not ITEM_ID_PATTERN.fullmatch(item_id) or not title or category not in VALID_WISH_CATEGORIES or status not in VALID_WISH_STATUSES:
        return None
    currency = text(item.get("currency"), 8).upper() or "RUB"
    try:
        price = float(item.get("price"))
        price = min(1_000_000_000, round(price * 100) / 100) if price > 0 else 0
    except Exception:
        price = 0
    try:
        priority = int(item.get("priority"))
    except Exception:
        priority = 2
    now = int(time.time() * 1000)
    return {
        "id": item_id,
        "title": title,
        "category": category,
        "status": status,
        "priority": priority if priority in VALID_WISH_PRIORITIES else 2,
        "price": price,
        "currency": currency if currency in VALID_CURRENCIES else "RUB",
        "note": text(item.get("note"), 2000) or "",
        "link": clean_url(item.get("link")) or "",
        "image": clean_url(item.get("image")) or "",
        "tags": clean_tags(item.get("tags")),
        "favorite": bool(item.get("favorite")),
        "addedAt": safe_int(item.get("addedAt"), now) or now,
        "updatedAt": safe_int(item.get("updatedAt"), now) or now,
    }


NORMALIZERS = {
    "watchlist": normalize_watchlist_item,
    "gamelist": normalize_gamelist_item,
    "setup": normalize_setup_item,
    "wishlist": normalize_wishlist_item,
}


def same_media(first: dict, second: dict) -> bool:
    """An ID match wins. Without a year, retain title-only matching for plain lists."""
    if first.get("id") and first["id"] == second.get("id"):
        return True
    def title(row):
        return " ".join(str(row.get("title") or "").casefold().split())

    years = {first.get("year"), second.get("year")} - {None, "", "-"}
    return (len(years) <= 1 and title(first) == title(second)
            and (first.get("title_only") or second.get("title_only")
                 or (first.get("type") or "game") == (second.get("type") or "game")))


class InvalidCollection(ValueError):
    def __init__(self, reason: str, **details: int):
        super().__init__(reason)
        self.payload = {"error": "invalid_items", "reason": reason, **details}


class CollectionsService:
    """Бизнес-логика чтения, нормализации, валидации и кэширования коллекций."""

    def __init__(
        self,
        repository: CollectionsRepository,
        *,
        list_specs: dict[str, dict[str, Any]] = LIST_SPECS,
        cache: dict[str, dict[str, Any]] | None = None,
        cache_lock: threading.Lock | None = None,
    ) -> None:
        self._repo = repository
        self._specs = list_specs
        self._generation = 0
        self._cache = cache if cache is not None else {}
        self._cache_lock = cache_lock if cache_lock is not None else threading.Lock()

    def normalize_items(self, name: str, raw_items: list[Any]) -> list[dict[str, Any]]:
        spec = self._specs[name]
        normalizer = NORMALIZERS[spec["normalizer"]]
        if len(raw_items) > spec["max_items"]:
            raise InvalidCollection("capacity", limit=spec["max_items"])
        seen = set()
        normalized = []
        for index, raw in enumerate(raw_items):
            try:
                item = normalizer(raw)
            except (TypeError, ValueError, OverflowError):
                item = None
            if not item or len(str(raw.get("id")).strip()) > 120:
                raise InvalidCollection("invalid_item", index=index)
            if item["id"] in seen:
                raise InvalidCollection("duplicate_id", index=index)
            seen.add(item["id"])
            normalized.append(item)
        return normalized

    def _publish(self, key: str, state: CollectionState, generation: int) -> None:
        with self._cache_lock:
            current = self._cache.get(key)
            if generation != self._generation or (current and current["revision"] > state["revision"]):
                return
            self._cache[key] = {"ts": time.time(), "revision": state["revision"], "items": list(state["items"])}

    def read_list(self, name: str, *, use_cache: bool = True, owner: str = DEFAULT_PROFILE) -> CollectionState:
        cache_key = collection_key(owner, name)
        if use_cache:
            ttl = self._specs[name]["cache_ttl"]
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached and cached["ts"] > time.time() - ttl:
                    return {"revision": cached["revision"], "items": list(cached["items"])}

        with self._cache_lock:
            generation = self._generation
        state = self._repo.get_state(name, owner=owner)
        self._publish(cache_key, state, generation)
        return state

    def update_list_atomic(
        self,
        name: str,
        expected_revision: int,
        items: list[dict[str, Any]],
        owner: str = DEFAULT_PROFILE,
    ) -> tuple[bool, CollectionState]:
        with self._cache_lock:
            generation = self._generation
        ok, state = self._repo.update_atomic(name, expected_revision, items, owner=owner)
        cache_key = collection_key(owner, name)
        self._publish(cache_key, state, generation)
        return ok, state

    def save_raw_list(
        self,
        name: str,
        expected_revision: int,
        raw_items: list[Any],
        owner: str = DEFAULT_PROFILE,
    ) -> tuple[bool, CollectionState]:
        cleaned = self.normalize_items(name, raw_items)
        return self.update_list_atomic(name, expected_revision, cleaned, owner=owner)

    def get_meta_map(self, owner: str = DEFAULT_PROFILE) -> dict[str, dict[str, int]]:
        """Возвращает метаданные ревизий и времени обновления коллекций профиля."""
        return self._repo.get_meta_map(owner)

    def get_wrapped_collection_rows(self, owner: str = DEFAULT_PROFILE) -> dict[str, list[dict[str, Any]]]:
        """Возвращает исходные строки коллекций для сервиса Wrapped."""
        return self._repo.get_wrapped_collection_rows(owner)

    def restore_backup(
        self,
        raw_collections: dict[str, Any],
        owner: str = DEFAULT_PROFILE,
    ) -> tuple[bool, str | None, dict[str, int]]:
        """Нормализует, атомарно восстанавливает коллекции и синхронно обновляет единый кэш."""
        to_restore: dict[str, list[dict[str, Any]]] = {}
        for name, spec in self._specs.items():
            if name not in raw_collections:
                continue
            entry = raw_collections[name]
            raw_items = (
                entry.get("items")
                if isinstance(entry, dict)
                else (entry if isinstance(entry, list) else None)
            )
            if not isinstance(raw_items, list):
                return False, name, {}
            try:
                to_restore[name] = self.normalize_items(name, raw_items)
            except InvalidCollection:
                return False, name, {}

        restored = self._repo.restore_collections_atomic(to_restore, owner=owner)
        now = time.time()
        counts: dict[str, int] = {}
        with self._cache_lock:
            self._generation += 1
            for name, (next_rev, stored) in restored.items():
                self._cache[collection_key(owner, name)] = {
                    "ts": now,
                    "revision": next_rev,
                    "items": list(stored),
                }
                counts[name] = len(stored)
        return True, None, counts

    def cache_entry_count(self) -> int:
        with self._cache_lock:
            return len(self._cache)

    def invalidate_cache(self, owner: str | None = None) -> int:
        """Сбрасывает кэш коллекций целиком или для конкретного профиля."""
        with self._cache_lock:
            self._generation += 1
            if owner is None:
                count = len(self._cache)
                self._cache.clear()
                return count
            prefix = f"{owner}:" if owner != DEFAULT_PROFILE else ""
            if prefix:
                keys = [k for k in self._cache if k.startswith(prefix)]
            else:
                keys = [k for k in self._cache if ":" not in k]
            for k in keys:
                self._cache.pop(k, None)
            return len(keys)
