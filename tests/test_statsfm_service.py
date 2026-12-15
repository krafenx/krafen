from __future__ import annotations

import unittest
from unittest.mock import patch

from krafen_app.services import statsfm_service


class FakeResponse:
    status_code = 200
    ok = True

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


class StatsFmServiceTests(unittest.TestCase):
    def setUp(self):
        statsfm_service._cache.clear()

    @patch("krafen_app.services.statsfm_service.requests.get")
    def test_public_summary_and_top_tracks(self, get):
        def response(url, **kwargs):
            if url.endswith("/streams/stats"):
                return FakeResponse({"items": {"durationMs": 18_240_000, "count": 139}})
            if url.endswith("/top/tracks"):
                return FakeResponse({"items": [{"track": {
                    "name": "Example", "artists": [{"name": "Artist"}],
                    "albums": [{"name": "Album", "image": "https://cdn.example/cover.jpg"}],
                }, "streams": 4, "playedMs": 500_000}]})
            return FakeResponse({"item": {"displayName": "Listener", "customId": "listener",
                                            "image": "https://cdn.example/avatar.jpg",
                                            "privacySettings": {"streamStats": True}}})
        get.side_effect = response
        result = statsfm_service.fetch_widget("listener")
        self.assertEqual(result["minutes"], 304)
        self.assertEqual(result["streams"], 139)
        self.assertEqual(result["top_tracks"][0]["artist"], "Artist")
        self.assertEqual(result["top_tracks"][0]["minutes"], 8)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(statsfm_service.fetch_widget("listener"), result)
        self.assertEqual(get.call_count, 3)

    @patch("krafen_app.services.statsfm_service.requests.get")
    def test_private_profile_is_not_served(self, get):
        get.return_value = FakeResponse({"item": {"privacySettings": {"streamStats": False}}})
        with self.assertRaises(statsfm_service.StatsFmError):
            statsfm_service.fetch_widget("private")
        self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
