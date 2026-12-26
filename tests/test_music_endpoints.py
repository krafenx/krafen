"""Unit-тесты устойчивости и диагностики музыкальных эндпоинтов /api/lastfm и /api/spotify."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server


def _fake_request(path: str = "/api/lastfm", client_host: str = "203.0.113.42") -> SimpleNamespace:
    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        method="GET",
        headers={},
        query_params={},
        client=SimpleNamespace(host=client_host),
    )


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        *,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        raise_json: bool = False,
    ) -> None:
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._json_data = json_data
        self._raise_json = raise_json
        self.headers = headers or {}
        if content is not None:
            self.content = content
        elif json_data is not None:
            self.content = json.dumps(json_data).encode("utf-8")
        else:
            self.content = b""

    def json(self) -> Any:
        if self._raise_json:
            raise ValueError("not json")
        return self._json_data


class MusicEndpointsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.object(server._admin_service, "spotify_playback_enabled", return_value=True))
        server._api_cache.clear()
        server._rate_limiter.clear()

    def tearDown(self) -> None:
        server._api_cache.clear()
        server._rate_limiter.clear()

    def test_missing_art_resolved_by_exact_track_and_cached(self):
        track_id = "A" * 22
        url = "https://open.spotify.com/track/" + track_id
        art = "https://image-cdn-fa.spotifycdn.com/image/ab67616d00001e02example"
        req = _fake_request("/api/music-cover/" + track_id)
        with mock.patch.object(server.requests, "get", return_value=_FakeResponse(200, {"thumbnail_url": art})) as get:
            self.assertEqual(server.music_cover(track_id, req).status_code, 404)
            get.assert_not_called()
            server.cached_api_set("listenbrainz_stale", 900, 200, {"recent": [{"url": url + "?si=example"}]})
            for _ in range(2):
                response = server.music_cover(track_id, req)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["location"], art)
            get.assert_called_once()
            self.assertEqual(get.call_args.kwargs["params"], {"url": url})

    def test_cover_timeout_is_cached_separately_from_music(self):
        track_id = "B" * 22
        track = {"url": "https://open.spotify.com/track/" + track_id}
        server.cached_api_set("spotify_stale", 900, 200, {"track": track})
        with mock.patch.object(server.requests, "get", side_effect=requests.Timeout()) as get:
            for _ in range(2):
                self.assertEqual(server.music_cover(track_id, _fake_request()).status_code, 404)
            get.assert_called_once()
        self.assertEqual(server.cached_api_get("spotify_stale")[1]["track"], track)

    def test_yandex_first_without_auth_and_cached(self):
        track = {"name": "Song", "artist": "Artist", "image": "https://example.org/art"}
        data = server._music_payload(track, [])
        key = server._cover_identity(track)
        self.assertEqual(data["track"]["yandexArt"], "/api/music-art/" + key + "?yandex=true")
        server.cached_api_set("spotify_stale", 900, 200, data)
        uri = "avatars.yandex.net/get-music-content/123/abc/%%"
        row = {"title": "Song", "artists": [{"name": "Artist"}], "albums": [{"coverUri": uri}]}
        rows = [dict(row, artists=[{"name": "Wrong"}], coverUri=uri), dict(row, albums=[], coverUri="evil.example/%%"), row]
        response = _FakeResponse(200, {"result": {"tracks": {"results": rows}}})
        with mock.patch.object(server.requests, "get", return_value=response) as get:
            for _ in range(2):
                result = server.music_art(key, _fake_request(), yandex=True)
                self.assertEqual(result.headers["location"], "https://" + uri.replace("%%", "400x400"))
            get.assert_called_once()
            self.assertNotIn("headers", get.call_args.kwargs)
            self.assertNotIn("auth", get.call_args.kwargs)

    def test_yandex_unavailable_preserves_fallback(self):
        track = {"name": "Song", "artist": "Artist", "image": "https://example.org/art"}
        for failure in (_FakeResponse(451), requests.Timeout()):
            server._api_cache.clear()
            server.cached_api_set("listenbrainz_stale", 900, 200, {"track": track})
            with mock.patch.object(server.requests, "get", side_effect=[failure]) as get:
                key = server._cover_identity(track)
                response = server.music_art(key, _fake_request(), yandex=True)
                self.assertEqual(response.status_code, 404 if isinstance(failure, requests.Timeout) else 204)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["X-Yandex-Art"], "request-error" if isinstance(failure, requests.Timeout) else "http-451")
                self.assertIsNone(server._yandex_art(track))
                self.assertEqual(server._music_payload(track, [])["track"], track)
                get.assert_called_once()

    def test_yandex_retries_after_cooldown_but_caches_actual_miss(self):
        track = {"artist": "Artist", "name": "Song"}
        key = server._cover_identity(track)
        empty = _FakeResponse(200, {"result": {"tracks": {"results": []}}})
        for failure, metric, status, seconds in (
            (_FakeResponse(451), "yandex_restricted", 204, 21600),
            (_FakeResponse(503), "yandex_errors", 404, 60),
            (requests.Timeout(), "yandex_timeouts", 404, 60),
        ):
            now = [0]
            with (
                self.subTest(metric=metric),
                mock.patch.object(server, "_api_cache", server.ApiCache(now_fn=lambda: now[0])),
                mock.patch.object(server.requests, "get", side_effect=[failure, empty]) as get,
                mock.patch.object(server._analytics_service, "record_artwork") as events,
            ):
                server.cached_api_set("listenbrainz_stale", seconds + 10, 200, {"track": track})
                for elapsed in (0, seconds - 1):
                    now[0] = elapsed
                    self.assertEqual(server.music_art(key, _fake_request(), True).status_code, status)
                    self.assertNotIn("yandexArt", server._music_payload(dict(track), [])["track"])
                get.assert_called_once()
                self.assertEqual(events.call_args.kwargs[metric], 1)
                self.assertEqual(events.call_args.kwargs.get("yandex_errors", 0), int(status != 204))
                self.assertIsNone(server.cached_api_get("yandex_art:" + key))
                now[0] = seconds
                self.assertIn("yandexArt", server._music_payload(dict(track), [])["track"])
                for _ in range(2):
                    self.assertEqual(server.music_art(key, _fake_request(), True).headers["X-Yandex-Art"], "no-match")
                self.assertEqual(get.call_count, 2)
                self.assertEqual(events.call_count, 2)
                self.assertEqual(events.call_args.kwargs["yandex_misses"], 1)

    def test_cover_without_provider_id(self):
        track = {"name": "Song (Remix)", "artist": "Artist", "album": "Song"}
        identity = server._cover_identity(track)
        art = "https://is1-ssl.mzstatic.com/image/thumb/Music/100x100bb.jpg"
        row = {"trackName": "Song (remix)", "artistName": "Artist & Guest", "artworkUrl100": art}
        server.cached_api_set("listenbrainz_stale", 900, 200, {"track": track})
        with mock.patch.object(server.requests, "get", return_value=_FakeResponse(200, {"results": [row]})) as get:
            self.assertEqual(server.music_art(identity, _fake_request()).headers["location"], art)
            self.assertEqual(server.music_art(identity, _fake_request()).headers["location"], art)
            get.assert_called_once()
            self.assertIsNone(server._catalog_art(dict(track, artist="Other")))
            self.assertIsNone(server._catalog_art(dict(track, name="Song")))

    def test_cover_from_another_track_on_same_album(self):
        track = {"artist": "Artist", "name": "Song (prod. by Guest)", "album": "Release"}
        art = "https://is1-ssl.mzstatic.com/image/thumb/Music/100x100bb.jpg"
        row = {"artistName": "Artist & Guest", "trackName": "Another song",
               "collectionName": "Release", "artworkUrl100": art}
        for album, expected in (("Release", art), ("Other", None)):
            with self.subTest(album=album), mock.patch.object(server.requests, "get", side_effect=[
                _FakeResponse(200, {"results": []}), _FakeResponse(200, {"results": [row]})
            ]) as get:
                self.assertEqual(server._catalog_art(dict(track, album=album)), expected)
                self.assertEqual(get.call_args.kwargs["params"]["term"], "Artist " + album)

    def test_deezer_cover_without_album(self):
        track = {"artist": "Baby Cute", "name": "След", "album": ""}
        art = "https://cdn-images.dzcdn.net/images/cover/3fb62a64a0b93edbc38e1d4df61bc042/250x250-000000-80-0-0.jpg"
        for artist, expected in (("Baby Cute", art), ("Other", None)):
            row = {"artist": {"name": artist}, "title": "След", "album": {"cover_medium": art}}
            with self.subTest(artist=artist), mock.patch.object(server.requests, "get", side_effect=[
                _FakeResponse(200, {"results": []}), _FakeResponse(200, {"data": [row]})
            ]):
                self.assertEqual(server._catalog_art(track), expected)

    def test_lastfm_missing_key_returns_503(self) -> None:
        with mock.patch.object(server, "LASTFM_API_KEY", ""), mock.patch.object(server, "LASTFM_USER", "krafen"):
            resp = server.lastfm(_fake_request())
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(json.loads(resp.body), {"error": "lastfm_key_missing"})

    def test_lastfm_success_sets_user_agent_and_stale_fallback_on_rate_limit(self) -> None:
        ok_payload = {
            "recenttracks": {
                "track": [
                    {
                        "name": "Track One",
                        "artist": {"#text": "Artist A"},
                        "album": {"#text": "Album A"},
                        "image": [{"#text": "https://lastfm.freetls.fastly.net/i/u/cover.jpg"}],
                        "url": "https://www.last.fm/music/Artist+A/_/Track+One",
                        "@attr": {"nowplaying": "true"},
                    },
                    {
                        "name": "Track Two",
                        "artist": {"#text": "Artist B"},
                        "album": {"#text": "Album B"},
                        "image": [],
                        "url": "https://www.last.fm/music/Artist+B/_/Track+Two",
                        "date": {"uts": "1700000000"},
                    },
                ]
            }
        }
        seen_headers: list[dict[str, str]] = []

        def _fake_get(*args: Any, **kwargs: Any) -> _FakeResponse:
            seen_headers.append(dict(kwargs.get("headers") or {}))
            return _FakeResponse(200, ok_payload)

        with (
            mock.patch.object(server, "LASTFM_API_KEY", "secret-lfm-key"),
            mock.patch.object(server, "LASTFM_USER", "krafen"),
            mock.patch.object(server.requests, "get", side_effect=_fake_get),
        ):
            resp = server.lastfm(_fake_request())
            self.assertEqual(resp.status_code, 200)
            body = json.loads(resp.body)
            self.assertEqual(body["track"]["name"], "Track One")
            self.assertTrue(body["track"]["nowPlaying"])
            self.assertEqual(len(body["recent"]), 1)
            self.assertEqual(seen_headers[0]["User-Agent"], "krafen-site/2.0")

            # Имитируем истечение свежего 5с кэша, но сохранённый lastfm_stale + 429 от Last.fm
            server._api_cache.invalidate("lastfm")
            buf = io.StringIO()
            with (
                mock.patch.object(
                    server.requests,
                    "get",
                    return_value=_FakeResponse(
                        429,
                        {"error": 29, "message": "Rate limit exceeded"},
                        headers={"Retry-After": "90"},
                    ),
                ) as get_mock,
                contextlib.redirect_stdout(buf),
            ):
                stale_resp = server.lastfm(_fake_request())
                self.assertEqual(stale_resp.status_code, 200)
                stale_body = json.loads(stale_resp.body)
                self.assertTrue(stale_body["stale"])
                self.assertEqual(stale_body["track"]["name"], "Track One")
                self.assertFalse(stale_body["track"]["nowPlaying"])

                # Повторный запрос берётся из кэша, не долбя Last.fm
                cached_resp = server.lastfm(_fake_request())
                self.assertEqual(cached_resp.status_code, 200)
                self.assertEqual(get_mock.call_count, 1)

            log_out = buf.getvalue()
            self.assertIn("[lastfm] rate_limited:", log_out)
            self.assertNotIn("secret-lfm-key", log_out)

    def test_lastfm_permanent_errors_bypass_stale_and_redact_secrets(self) -> None:
        server.cached_api_set(
            "lastfm_stale",
            900.0,
            200,
            {"track": {"name": "Old", "artist": "A", "nowPlaying": True}, "recent": []},
        )
        for status_code, body, expected_reason in (
            (403, {"error": 10, "message": "Invalid API key - secret-lfm-key"}, "invalid_or_suspended_key"),
            (200, {"error": 26, "message": "Suspended API key"}, "invalid_or_suspended_key"),
            (403, {"error": 17, "message": "Login: User required to be logged in"}, "private_recent_tracks"),
            (403, None, "upstream_forbidden"),
        ):
            server._api_cache.invalidate("lastfm")
            buf = io.StringIO()
            resp_obj = (
                _FakeResponse(status_code, content=b"<html>Forbidden</html>", raise_json=True)
                if body is None
                else _FakeResponse(status_code, body)
            )
            with (
                mock.patch.object(server, "LASTFM_API_KEY", "secret-lfm-key"),
                mock.patch.object(server, "LASTFM_USER", "krafen"),
                mock.patch.object(server.requests, "get", return_value=resp_obj),
                contextlib.redirect_stdout(buf),
            ):
                resp = server.lastfm(_fake_request())
            self.assertEqual(resp.status_code, 502)
            parsed = json.loads(resp.body)
            self.assertEqual(parsed["error"], "lastfm_unavailable")
            self.assertEqual(parsed["reason"], expected_reason)
            self.assertNotIn("secret-lfm-key", buf.getvalue())

    def test_lastfm_exception_redacts_api_key_in_logs_and_caches_failure(self) -> None:
        buf = io.StringIO()
        exc = requests.exceptions.ConnectTimeout(
            "HTTPSConnectionPool(host='ws.audioscrobbler.com', port=443): "
            "Read timed out for /2.0/?method=user.getrecenttracks&api_key=my_secret_123&user=krafen"
        )
        with (
            mock.patch.object(server, "LASTFM_API_KEY", "my_secret_123"),
            mock.patch.object(server, "LASTFM_USER", "krafen"),
            mock.patch.object(server.requests, "get", side_effect=exc) as get_mock,
            contextlib.redirect_stdout(buf),
        ):
            r1 = server.lastfm(_fake_request())
            r2 = server.lastfm(_fake_request())
            self.assertEqual(get_mock.call_count, 1)

        self.assertEqual(r1.status_code, 502)
        self.assertEqual(r2.status_code, 502)
        self.assertEqual(json.loads(r1.body)["reason"], "request_failed")
        log_out = buf.getvalue()
        self.assertIn("[lastfm] request_failed:", log_out)
        self.assertNotIn("my_secret_123", log_out)
        self.assertIn("[REDACTED]", log_out)

    def test_spotify_caches_errors_logs_reason_and_uses_stale_on_429(self) -> None:
        player_ok = {
            "is_playing": True,
            "progress_ms": 12000,
            "item": {
                "name": "Spot Track",
                "duration_ms": 180000,
                "artists": [{"name": "Spot Artist"}],
                "album": {"name": "Spot Album", "images": [{"url": "https://i.scdn.co/image/abc"}]},
                "external_urls": {"spotify": "https://open.spotify.com/track/123"},
            },
        }
        with (
            mock.patch.object(server, "get_spotify_access_token", return_value="tok_secret_xyz"),
            mock.patch.object(server, "_get_spotify_recent_tracks", return_value=[]),
            mock.patch.object(server.requests, "get", return_value=_FakeResponse(200, player_ok)),
        ):
            ok_resp = server.spotify(_fake_request("/api/spotify"))
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(json.loads(ok_resp.body)["track"]["nowPlaying"])

        server._api_cache.invalidate("spotify")
        buf = io.StringIO()
        with (
            mock.patch.object(server, "get_spotify_access_token", return_value="tok_secret_xyz"),
            mock.patch.object(
                server.requests,
                "get",
                return_value=_FakeResponse(429, {"error": {"message": "Too many requests"}}, headers={"Retry-After": "45"}),
            ) as get_mock,
            contextlib.redirect_stdout(buf),
        ):
            r_stale = server.spotify(_fake_request("/api/spotify"))
            r_cached = server.spotify(_fake_request("/api/spotify"))
            self.assertEqual(get_mock.call_count, 1)
        self.assertEqual(r_stale.status_code, 200)
        self.assertEqual(r_cached.status_code, 200)
        self.assertTrue(json.loads(r_stale.body)["stale"])
        self.assertFalse(json.loads(r_stale.body)["track"]["nowPlaying"])
        self.assertNotIn("tok_secret_xyz", buf.getvalue())

        # 401 после refresh не отдаёт stale, а возвращает 502 и кэширует ошибку
        server._api_cache.invalidate("spotify", "spotify_stale")
        buf2 = io.StringIO()
        with (
            mock.patch.object(server, "get_spotify_access_token", return_value="tok_secret_xyz"),
            mock.patch.object(
                server.requests,
                "get",
                return_value=_FakeResponse(401, {"error": {"message": "Invalid access token"}}),
            ),
            contextlib.redirect_stdout(buf2),
        ):
            r_401 = server.spotify(_fake_request("/api/spotify"))
        self.assertEqual(r_401.status_code, 502)
        self.assertEqual(json.loads(r_401.body)["error"], "spotify_reauthorization_required")
        self.assertIn("[spotify] http_401:", buf2.getvalue())

    def test_slow_listenbrainz_shares_refresh_and_serves_cached_track(self):
        release = threading.Event()
        paths = []

        def slow(url, **kwargs):
            paths.append(url.rsplit("/", 1)[-1])
            release.wait(6)
            items = [{"track_metadata": {"track_name": "Fresh"}}] if url.endswith("/playing-now") else []
            return _FakeResponse(200, {"payload": {"listens": items}})

        request = _fake_request("/api/listenbrainz")
        with mock.patch.object(server, "LISTENBRAINZ_USER", "test"), mock.patch.object(server.requests, "get", slow):
            try:
                self.assertEqual(server.listenbrainz(request).status_code, 202)
                server.cached_api_set("listenbrainz_stale", 900, 200, {"track": {"name": "Old", "nowPlaying": True}})
                result = json.loads(server.listenbrainz(request).body)
                self.assertTrue(result["stale"])
                self.assertFalse(result["track"]["nowPlaying"])
                self.assertEqual(result["track"]["name"], "Old")
            finally:
                release.set()
                server._lb_refresh.result(timeout=3)
            self.assertEqual(json.loads(server.listenbrainz(request).body)["track"]["name"], "Fresh")
            self.assertCountEqual(paths, ["playing-now", "listens"])

    def test_listenbrainz_track_does_not_wait_for_history(self):
        release = threading.Event()

        def slow_history(url, **kwargs):
            if url.endswith("/listens"):
                release.wait(6)
                return _FakeResponse(200, {"payload": {"listens": []}})
            return _FakeResponse(200, {"payload": {"listens": [{"track_metadata": {"track_name": "Live"}}]}})

        with mock.patch.object(server, "LISTENBRAINZ_USER", "test"), mock.patch.object(server.requests, "get", slow_history):
            try:
                result = json.loads(server.listenbrainz(_fake_request("/api/listenbrainz")).body)
                self.assertEqual(result["track"]["name"], "Live")
                self.assertFalse(server._lb_refresh.done())
            finally:
                release.set()
                server._lb_refresh.result(timeout=3)

    def test_listenbrainz_missing_user_returns_503(self) -> None:
        with mock.patch.object(server, "LISTENBRAINZ_USER", ""):
            resp = server.listenbrainz(_fake_request("/api/listenbrainz"))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(json.loads(resp.body), {"error": "listenbrainz_user_missing"})

    def test_listenbrainz_playing_now_listens_og_and_stale_fallback(self) -> None:
        rel_uuid = "11111111-2222-3333-4444-555555555555"
        rec_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        np_payload = {
            "payload": {
                "playing_now": True,
                "listens": [
                    {
                        "track_metadata": {
                            "track_name": "Live Song",
                            "artist_name": "Live Artist",
                            "release_name": "Live Album",
                            "mbid_mapping": {
                                "release_mbid": rel_uuid,
                                "recording_mbid": rec_uuid,
                            },
                        }
                    }
                ],
            }
        }
        listens_payload = {
            "payload": {
                "listens": [
                    {
                        "listened_at": 1700000100,
                        "track_metadata": {
                            "track_name": "Live Song",
                            "artist_name": "Live Artist",
                        },
                    },
                    {
                        "listened_at": 1700000000,
                        "track_metadata": {
                            "track_name": "Prev Song",
                            "artist_name": "Prev Artist",
                            "release_name": "Prev Album",
                            "additional_info": {
                                "origin_url": "https://open.spotify.com/track/xyz",
                            },
                        },
                    },
                ]
            }
        }

        def _fake_get(url: str, **kwargs: Any) -> _FakeResponse:
            if url.endswith("/playing-now"):
                return _FakeResponse(200, np_payload)
            return _FakeResponse(200, listens_payload)

        with (
            mock.patch.object(server, "LISTENBRAINZ_USER", "krafen"),
            mock.patch.object(server.requests, "get", side_effect=_fake_get),
        ):
            resp = server.listenbrainz(_fake_request("/api/listenbrainz"))
            self.assertEqual(resp.status_code, 200)
            body = json.loads(resp.body)
            self.assertEqual(body["track"]["name"], "Live Song")
            self.assertTrue(body["track"]["nowPlaying"])
            self.assertEqual(body["track"]["image"], f"https://coverartarchive.org/release/{rel_uuid}/front-250")
            self.assertEqual(body["track"]["url"], f"https://musicbrainz.org/recording/{rec_uuid}")
            self.assertEqual(len(body["recent"]), 1)
            self.assertEqual(body["recent"][0]["name"], "Prev Song")
            self.assertEqual(body["recent"][0]["url"], "https://open.spotify.com/track/xyz")

            # _og_fetch_live_track подхватывает кэш listenbrainz, если spotify не настроен
            with mock.patch.object(server, "SPOTIFY_CLIENT_ID", ""), mock.patch.object(server, "SPOTIFY_CLIENT_SECRET", ""):
                og_track = server._og_fetch_live_track()
            self.assertIsNotNone(og_track)
            self.assertEqual(og_track["name"], "Live Song")

        # 429 -> отдаёт listenbrainz_stale с nowPlaying=False
        server._api_cache.invalidate("listenbrainz")
        buf = io.StringIO()
        with (
            mock.patch.object(server, "LISTENBRAINZ_USER", "krafen"),
            mock.patch.object(
                server.requests,
                "get",
                return_value=_FakeResponse(429, {"error": "Too many requests"}, headers={"Retry-After": "40"}),
            ) as get_mock,
            contextlib.redirect_stdout(buf),
        ):
            r_stale = server.listenbrainz(_fake_request("/api/listenbrainz"))
            r_cached = server.listenbrainz(_fake_request("/api/listenbrainz"))
            self.assertEqual(get_mock.call_count, 1)
        self.assertEqual(r_stale.status_code, 200)
        self.assertEqual(r_cached.status_code, 200)
        stale_body = json.loads(r_stale.body)
        self.assertTrue(stale_body["stale"])
        self.assertFalse(stale_body["track"]["nowPlaying"])
        self.assertIn("[listenbrainz] rate_limited:", buf.getvalue())

    def test_listenbrainz_idle_uses_latest_listen_and_404_bypasses_stale(self) -> None:
        server.cached_api_set(
            "listenbrainz_stale",
            900.0,
            200,
            {"track": {"name": "Old", "artist": "A", "nowPlaying": True}, "recent": []},
        )

        def _fake_idle(url: str, **kwargs: Any) -> _FakeResponse:
            if url.endswith("/playing-now"):
                return _FakeResponse(200, {"payload": {"count": 0, "playing_now": True, "listens": [], "user_id": "krafen"}})
            return _FakeResponse(
                200,
                {
                    "payload": {
                        "listens": [
                            {"listened_at": 1700000200, "track_metadata": {"track_name": "Latest", "artist_name": "Art1"}},
                            {"listened_at": 1700000100, "track_metadata": {"track_name": "Older", "artist_name": "Art2"}},
                        ]
                    }
                },
            )

        with (
            mock.patch.object(server, "LISTENBRAINZ_USER", "krafen"),
            mock.patch.object(server.requests, "get", side_effect=_fake_idle),
        ):
            resp = server.listenbrainz(_fake_request("/api/listenbrainz"))
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.body)
        self.assertEqual(body["track"]["name"], "Latest")
        self.assertFalse(body["track"]["nowPlaying"])
        self.assertEqual([x["name"] for x in body["recent"]], ["Older"])

        server._api_cache.invalidate("listenbrainz")
        buf = io.StringIO()
        with (
            mock.patch.object(server, "LISTENBRAINZ_USER", "missing_user"),
            mock.patch.object(
                server.requests,
                "get",
                return_value=_FakeResponse(404, {"error": "User missing_user not found"}),
            ),
            contextlib.redirect_stdout(buf),
        ):
            r_404 = server.listenbrainz(_fake_request("/api/listenbrainz"))
        self.assertEqual(r_404.status_code, 502)
        self.assertEqual(json.loads(r_404.body)["reason"], "user_not_found")
        self.assertIn("[listenbrainz] user_not_found:", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
