"""Сервис расчёта годовых и общих итогов (`/api/wrapped`)."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from typing import Any, Protocol


class WrappedCollectionsProvider(Protocol):
    """Узкий интерфейс источника строк коллекций (watchlist/gamelist) для Wrapped."""

    def get_wrapped_collection_rows(self, owner: str) -> dict[str, list[dict[str, Any]]]: ...


class WrappedVodProvider(Protocol):
    """Узкий интерфейс источника записей VOD для Wrapped."""

    def list_wrapped_rows(self) -> list[dict[str, Any]]: ...


class WrappedSourceProvider(Protocol):
    """Узкий интерфейс источника коллекций и VOD для расчёта Wrapped без прямого SQL."""

    def get_wrapped_rows(self, owner: str) -> dict[str, list[dict[str, Any]]]: ...


class CompositeWrappedSourceProvider:
    """Агрегирует независимые источники коллекций и VOD в единый WrappedSourceProvider."""

    def __init__(
        self,
        collections_provider: WrappedCollectionsProvider,
        vod_provider: WrappedVodProvider | None,
    ) -> None:
        self._collections = collections_provider
        self._vods = vod_provider

    def get_wrapped_rows(self, owner: str) -> dict[str, list[dict[str, Any]]]:
        col_rows = self._collections.get_wrapped_collection_rows(owner)
        return {
            "watchlist": list(col_rows.get("watchlist") or []),
            "gamelist": list(col_rows.get("gamelist") or []),
            "vods": list(self._vods.list_wrapped_rows()) if self._vods else [],
        }


class WrappedService:
    """Агрегирует статистику просмотров, игр и записей стримов за выбранный год или за всё время."""

    def __init__(
        self,
        source_provider: WrappedSourceProvider,
        *,
        analytics_repository: Any = None,
        analytics_service: Any = None,
    ) -> None:
        self._source = source_provider
        self._analytics_repo = analytics_repository
        self._analytics_svc = analytics_service

    def get_wrapped_stats(self, *, owner: str = "krafen", target_year: str = "all") -> dict[str, Any]:
        rows = self._source.get_wrapped_rows(owner)
        w_rows = rows.get("watchlist") or []
        g_rows = rows.get("gamelist") or []
        vod_rows = rows.get("vods") or []

        all_years: set[str] = set()

        def _extract_year(ts: Any, fallback_year: Any) -> str | None:
            if ts:
                try:
                    num = float(ts)
                    sec = num / 1000.0 if num > 2e10 else num
                    y = datetime.fromtimestamp(sec).year
                    if 2000 <= y <= 2100:
                        sy = str(y)
                        all_years.add(sy)
                        return sy
                except Exception:
                    pass
            fy = str(fallback_year or "").strip()
            if len(fy) >= 4 and fy[:4].isdigit():
                y_str = fy[:4]
                if 2000 <= int(y_str) <= 2100:
                    all_years.add(y_str)
                    return y_str
            return None

        w_parsed: list[dict[str, Any]] = []
        for r in w_rows:
            d = dict(r)
            d["act_year"] = _extract_year(d.get("added_at"), d.get("year"))
            w_parsed.append(d)

        g_parsed: list[dict[str, Any]] = []
        for r in g_rows:
            d = dict(r)
            d["act_year"] = _extract_year(d.get("added_at"), d.get("year"))
            try:
                d["platforms"] = json.loads(d.get("platforms_json") or "[]")
            except Exception:
                d["platforms"] = []
            try:
                d["genres"] = json.loads(d.get("genres_json") or "[]")
            except Exception:
                d["genres"] = []
            g_parsed.append(d)

        vod_parsed: list[dict[str, Any]] = []
        for r in vod_rows:
            d = dict(r)
            st = str(d.get("started_at") or "")
            if len(st) >= 4 and st[:4].isdigit():
                y_str = st[:4]
                all_years.add(y_str)
                d["act_year"] = y_str
            else:
                d["act_year"] = None
            vod_parsed.append(d)

        years_list = sorted(list(all_years), reverse=True)
        if "all" not in years_list:
            years_list.append("all")

        selected = target_year
        if not selected or selected not in years_list:
            selected = years_list[0] if years_list else "all"

        def _match(it: dict[str, Any]) -> bool:
            return True if selected == "all" else it.get("act_year") == selected

        filtered_w = [w for w in w_parsed if _match(w)]
        filtered_g = [g for g in g_parsed if _match(g)]
        filtered_v = [v for v in vod_parsed if _match(v)]

        movies_count = sum(1 for w in filtered_w if w.get("type") == "movie")
        series_count = sum(1 for w in filtered_w if w.get("type") in ("tv", "series", "serial"))
        anime_count = sum(1 for w in filtered_w if w.get("type") == "anime")

        games_completed = sum(1 for g in filtered_g if g.get("status") in ("completed", "passed", "finished"))
        total_vod_s = sum(int(v.get("duration_s") or 0) for v in filtered_v)

        w_ratings = [float(w["rating"]) for w in filtered_w if float(w.get("rating") or 0) > 0]
        avg_w = round(sum(w_ratings) / len(w_ratings), 1) if w_ratings else 0.0

        g_ratings = [float(g["rating"]) for g in filtered_g if float(g.get("rating") or 0) > 0]
        avg_g = round(sum(g_ratings) / len(g_ratings), 1) if g_ratings else 0.0

        p_counter: Counter[str] = Counter()
        for g in filtered_g:
            for p in g.get("platforms", []):
                p_counter[p] += 1

        gen_counter: Counter[str] = Counter()
        for g in filtered_g:
            for gen in g.get("genres", []):
                gen_counter[gen] += 1

        top_m = sorted(
            [w for w in filtered_w if w.get("poster")],
            key=lambda x: (x.get("favorite") or 0, float(x.get("rating") or 0)),
            reverse=True,
        )[:6]

        top_g = sorted(
            [g for g in filtered_g if g.get("cover")],
            key=lambda x: (x.get("favorite") or 0, float(x.get("rating") or 0)),
            reverse=True,
        )[:6]

        return {
            "available_years": years_list,
            "selected_year": selected,
            "summary": {
                "total_watched": len(filtered_w),
                "movies_count": movies_count,
                "series_count": series_count,
                "anime_count": anime_count,
                "games_total": len(filtered_g),
                "games_completed": games_completed,
                "vods_count": len(filtered_v),
                "total_vod_hours": round(total_vod_s / 3600.0, 1),
                "avg_w_rating": avg_w,
                "avg_g_rating": avg_g,
            },
            "top_platforms": [{"name": p, "count": c} for p, c in p_counter.most_common(6)],
            "top_genres": [{"name": gn, "count": c} for gn, c in gen_counter.most_common(8)],
            "top_movies": [
                {
                    "title": m.get("title_ru") or m.get("title"),
                    "year": m.get("year"),
                    "rating": m.get("rating"),
                    "poster": m.get("poster"),
                    "favorite": bool(m.get("favorite")),
                    "type": m.get("type"),
                }
                for m in top_m
            ],
            "top_games": [
                {
                    "title": g.get("title"),
                    "year": g.get("year"),
                    "rating": g.get("rating"),
                    "cover": g.get("cover"),
                    "favorite": bool(g.get("favorite")),
                    "status": g.get("status"),
                }
                for g in top_g
            ],
        }
