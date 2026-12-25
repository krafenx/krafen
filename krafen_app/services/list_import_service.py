"""Сервис парсинга, обогащения и массового импорта списков (Shikimori JSON/XML, Steam, CSV)."""

from __future__ import annotations

import csv
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any, Protocol

from krafen_app.config import LIST_SPECS, VALID_TYPES
from krafen_app.security.url_safety import clean_url, text
from krafen_app.services.collections_service import (
    CollectionsService,
    normalize_gamelist_item,
    normalize_watchlist_item,
    safe_int,
)


class MediaSearchPort(Protocol):
    """Узкий интерфейс поиска метаданных медиа/игр без связывания импорта с HTTP или server.py."""

    def find_first(self, *, target: str, media_type: str, query: str) -> dict[str, Any] | None: ...


def _year_from(value: Any) -> str:
    match = re.search(r"\d{4}", str(value or ""))
    return match.group(0) if match else "-"


def parse_import_rows(target: str, raw_text: str) -> list[dict[str, Any]]:
    """Разбирает импортируемый список из JSON, MAL/Shikimori XML, CSV или построчного текста."""
    raw = (raw_text or "").strip()
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    status_wl_map = {
        "completed": "watched",
        "watched": "watched",
        "просмотрено": "watched",
        "2": "watched",
        "planned": "planned",
        "plan_to_watch": "planned",
        "watching": "watching",
        "смотрю": "watching",
        "в планах": "planned",
        "1": "watching",
        "0": "planned",
        "dropped": "dropped",
        "брошено": "dropped",
        "4": "dropped",
    }
    status_gl_map = {
        "completed": "completed",
        "played": "completed",
        "пройдено": "completed",
        "playing": "playing",
        "играю": "playing",
        "paused": "paused",
        "on_hold": "paused",
        "dropped": "dropped",
        "брошено": "dropped",
        "wishlist": "wishlist",
        "planned": "wishlist",
        "в планах": "wishlist",
    }

    if raw.startswith(("[", "{")):
        try:
            parsed = json.loads(raw)
            rows = (
                parsed
                if isinstance(parsed, list)
                else (
                    parsed.get("items")
                    or parsed.get("response", {}).get("games")
                    or parsed.get("games")
                    or []
                )
            )
            if isinstance(rows, list):
                for row in rows[:250]:
                    if not isinstance(row, dict):
                        continue
                    anime_obj = row.get("anime") if isinstance(row.get("anime"), dict) else {}
                    title = text(
                        row.get("title") or row.get("name") or anime_obj.get("name") or row.get("target_title"),
                        180,
                    )
                    if not title:
                        continue
                    title_ru = text(row.get("titleRu") or anime_obj.get("russian"), 180)
                    raw_st = str(row.get("status") or "").strip().lower()
                    if target == "gamelist":
                        playtime = int(row.get("playtime_forever") or 0)
                        st = status_gl_map.get(raw_st) or ("completed" if playtime >= 120 else "wishlist")
                    else:
                        st = status_wl_map.get(raw_st) or "planned"
                    raw_type = str(
                        row.get("type")
                        or ("anime" if anime_obj else ("game" if target == "gamelist" else "movie"))
                    ).lower()
                    out.append(
                        {
                            "title": title,
                            "titleRu": title_ru or None,
                            "year": text(row.get("year"), 10) or _year_from(anime_obj.get("aired_on")) or "-",
                            "type": raw_type,
                            "status": st,
                            "rating": float(row.get("score") or row.get("rating") or 0),
                            "poster": clean_url(row.get("poster") or row.get("cover") or row.get("image")),
                        }
                    )
                return out
        except Exception:
            pass

    if "<anime>" in raw.lower():
        try:
            root_xml = ET.fromstring(raw)
            for node in root_xml.findall(".//anime")[:250]:
                t_el = node.find("series_title") or node.find("title")
                s_el = node.find("my_status")
                sc_el = node.find("my_score")
                title = text(t_el.text if t_el is not None else "", 180)
                if not title:
                    continue
                st_raw = str((s_el.text if s_el is not None else "") or "").strip().lower()
                st = status_wl_map.get(st_raw, "planned")
                rating = safe_int(sc_el.text if sc_el is not None else 0, 0)
                out.append({"title": title, "year": "-", "type": "anime", "status": st, "rating": rating})
            if out:
                return out
        except Exception:
            pass

    lines = [ln for ln in raw.splitlines() if ln.strip()][:250]
    if lines and ("," in lines[0] or ";" in lines[0]):
        delim = ";" if lines[0].count(";") > lines[0].count(",") else ","
        reader = csv.reader(lines, delimiter=delim)
        for row_idx, cols in enumerate(reader):
            if not cols or not cols[0].strip():
                continue
            first_low = cols[0].strip().lower()
            if row_idx == 0 and first_low in {"title", "name", "название"}:
                continue
            title = text(cols[0], 180)
            col1 = text(cols[1], 24).lower() if len(cols) > 1 else ""
            col2 = text(cols[2], 24).lower() if len(cols) > 2 else ""
            col3 = cols[3].strip() if len(cols) > 3 else "0"
            col4 = text(cols[4], 10) if len(cols) > 4 else "-"
            if target == "gamelist":
                st = status_gl_map.get(col1) or status_gl_map.get(col2) or "completed"
                out.append({"title": title, "type": "game", "status": st, "rating": col3, "year": col4 or "-"})
            else:
                tp = col1 if col1 in VALID_TYPES else "movie"
                st = status_wl_map.get(col2) or status_wl_map.get(col1) or "watched"
                out.append({"title": title, "type": tp, "status": st, "rating": col3, "year": col4 or "-"})
        return out

    for ln in lines:
        out.append(
            {
                "title": text(ln, 180),
                "type": "game" if target == "gamelist" else "movie",
                "status": "wishlist" if target == "gamelist" else "planned",
                "rating": 0,
                "year": "-",
            }
        )
    return out


class ListImportService:
    """Выполняет нормализацию, обогащение и атомарное сохранение импортируемых списков."""

    def __init__(
        self,
        *,
        collections_service: CollectionsService,
        media_search: MediaSearchPort | None = None,
        list_specs: dict[str, dict[str, Any]] = LIST_SPECS,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._collections = collections_service
        self._media_search = media_search
        self._list_specs = list_specs
        self._now_fn = now_fn

    def import_list(
        self,
        body: dict[str, Any],
        *,
        owner: str,
    ) -> tuple[int, dict[str, Any], str]:
        target = text(body.get("target"), 20).lower()
        if target not in {"watchlist", "gamelist"}:
            return 400, {"error": "invalid_target"}, ""
        raw = str(body.get("raw") or "")
        enrich = bool(body.get("enrich", True))
        parsed = parse_import_rows(target, raw)
        if not parsed:
            return 400, {"error": "empty_or_unrecognized"}, ""

        state = self._collections.read_list(target, use_cache=False, owner=owner)
        existing_items = list(state.get("items") or [])
        seen_titles = {re.sub(r"\s+", " ", str(i.get("title") or "").strip().lower()) for i in existing_items}

        added_items: list[dict[str, Any]] = []
        skipped = 0
        enriched_cnt = 0
        now_ms = int(self._now_fn() * 1000)

        candidates = []
        for row in parsed:
            t_clean = text(row.get("title"), 180)
            t_norm = re.sub(r"\s+", " ", t_clean.lower())
            if not t_clean or t_norm in seen_titles:
                skipped += 1
                continue
            seen_titles.add(t_norm)
            candidates.append(row)

        remaining = max(0, self._list_specs[target]["max_items"] - len(existing_items))
        if len(candidates) > remaining:
            return 422, {"error": "capacity", "remaining": remaining, "requested": len(candidates)}, ""

        for idx, row in enumerate(candidates):
            t_clean = text(row.get("title"), 180)
            poster = row.get("poster")
            year_v = row.get("year") or "-"
            title_ru = row.get("titleRu")
            ext_id = f"imp_{target}_{now_ms}_{idx}"

            if enrich and not poster and enriched_cnt < 15 and self._media_search is not None:
                try:
                    tp = str(row.get("type") or ("game" if target == "gamelist" else "movie"))
                    first = self._media_search.find_first(target=target, media_type=tp, query=t_clean)
                    if isinstance(first, dict):
                        ext_id = first.get("id") or ext_id
                        poster = first.get("cover") or first.get("poster") or poster
                        year_v = first.get("year") or year_v
                        title_ru = first.get("titleRu") or title_ru
                        enriched_cnt += 1
                except Exception:
                    pass

            if target == "gamelist":
                norm_item = normalize_gamelist_item(
                    {
                        "id": ext_id,
                        "title": t_clean,
                        "year": year_v,
                        "status": row.get("status") or "wishlist",
                        "rating": row.get("rating") or 0,
                        "review": "",
                        "cover": poster,
                        "addedAt": now_ms + idx,
                        "updatedAt": now_ms + idx,
                    }
                )
            else:
                norm_item = normalize_watchlist_item(
                    {
                        "id": ext_id,
                        "title": t_clean,
                        "titleRu": title_ru,
                        "year": year_v,
                        "type": row.get("type") if row.get("type") in VALID_TYPES else "movie",
                        "status": row.get("status") or "planned",
                        "poster": poster,
                        "rating": row.get("rating") or 0,
                        "review": "",
                        "addedAt": now_ms + idx,
                        "updatedAt": now_ms + idx,
                    }
                )
            if norm_item:
                added_items.append(norm_item)

        if added_items:
            merged = added_items + existing_items
            self._collections.update_list_atomic(target, int(state["revision"]), merged, owner=owner)

        detail = f"{owner}/{target}: +{len(added_items)}, skip {skipped}"
        return 200, {"ok": True, "added": len(added_items), "skipped": skipped, "enriched": enriched_cnt}, detail
