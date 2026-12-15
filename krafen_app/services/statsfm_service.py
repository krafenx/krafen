"""Small read-only client/cache for the public stats.fm API."""
from __future__ import annotations

import threading
import time
from urllib.parse import quote

import requests

BASE_URL = "https://api.stats.fm/api/v1"
_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


class StatsFmError(Exception):
    pass


def _get(user_id: str, path: str, params: dict | None = None) -> dict:
    response = requests.get(
        f"{BASE_URL}/users/{quote(user_id, safe='')}{path}",
        params=params,
        headers={"Accept": "application/json", "User-Agent": "Krafen/1.0 (+https://krafen.me)"},
        timeout=10,
    )
    if response.status_code in (401, 403, 404):
        raise StatsFmError("profile_private_or_missing")
    if not response.ok:
        raise StatsFmError("upstream_error")
    data = response.json()
    return data if isinstance(data, dict) else {}


def fetch_widget(user_id: str, *, force: bool = False) -> dict:
    """Fetch a small, public 4-week summary and top tracks; cache for five minutes."""
    now = time.monotonic()
    with _lock:
        cached = _cache.get(user_id)
        if not force and cached and cached[0] > now:
            return cached[1]
    try:
        profile = _get(user_id, "").get("item") or {}
        privacy = profile.get("privacySettings") or {}
        if privacy.get("streamStats") is False or privacy.get("topTracks") is False:
            raise StatsFmError("profile_private_or_missing")
        stats = _get(user_id, "/streams/stats", {"range": "weeks"}).get("items") or {}
        tracks_response = _get(user_id, "/top/tracks", {"range": "weeks", "limit": "5"})
        tracks = tracks_response.get("items") or []
        normalized = []
        for row in tracks[:5]:
            track = row.get("track") if isinstance(row, dict) else None
            if not isinstance(track, dict):
                continue
            artists = track.get("artists") if isinstance(track.get("artists"), list) else []
            albums = track.get("albums") if isinstance(track.get("albums"), list) else []
            album = albums[0] if albums and isinstance(albums[0], dict) else {}
            normalized.append({
                "name": str(track.get("name") or "")[:200],
                "artist": ", ".join(str(a.get("name") or "") for a in artists if isinstance(a, dict))[:240],
                "album": str(album.get("name") or "")[:200],
                "image": str(album.get("image") or "")[:1000],
                "streams": int(row.get("streams") or 0),
                "minutes": round((row.get("playedMs") or 0) / 60000),
            })
        result = {
            "profile": {
                "display_name": str(profile.get("displayName") or profile.get("customId") or "stats.fm")[:100],
                "custom_id": str(profile.get("customId") or "")[:120],
                "avatar": str(profile.get("image") or "")[:1000],
            },
            "minutes": round((stats.get("durationMs") or 0) / 60000),
            "streams": int(stats.get("count") or 0),
            "top_tracks": normalized,
            "range": "4 недели",
        }
    except StatsFmError:
        raise
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        raise StatsFmError("upstream_error") from exc
    with _lock:
        _cache[user_id] = (time.monotonic() + 300, result)
    return result


def invalidate(user_id: str) -> None:
    with _lock:
        _cache.pop(user_id, None)
