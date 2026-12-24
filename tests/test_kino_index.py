import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from scripts.update_kino_ids import RECORD, refresh
from krafen_app.services.release_service import needs_restart


class KinoIndexTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'data/kino_ids.bin'
        self.path.parent.mkdir()
        self.original = RECORD.pack(2, 10) + RECORD.pack(3, 20)
        self.path.write_bytes(self.original)

    def test_same_query_after_replacement(self):
        cache = {}
        def remember(key, ttl, status, payload):
            cache[key] = (status, payload)

        def lookup():
            return json.loads(server.kino_search(None, 'example').body)['results']

        response = server.j({'results': [{'id': 'tmdb_movie_2'}]})
        with (patch.multiple(server, ROOT=self.root, _kino_snapshot=None,
                            cached_api_get=cache.get, cached_api_set=remember),
              patch.object(server, 'rate_limit'),
              patch.object(server, 'search_tmdb', return_value=response)):
            self.assertEqual(lookup(), [])
            refresh(self.path, lambda p: [(1, 10), (2, 42)] if p == 'P4947' else [(1, 20)])
            self.assertEqual(lookup()[0]['kp'], '42')
            self.path.write_bytes(b'bad')
            self.assertEqual(lookup()[0]['kp'], '42')
            self.path.write_bytes(RECORD.pack(4, 43))
            self.assertEqual(lookup()[0]['kp'], '43')
            self.assertFalse(needs_restart(['data/kino_ids.bin']))

    def test_partial_and_ambiguous_sources(self):
        with self.assertRaises(ValueError):
            refresh(self.path, lambda p: [(1, 11)] if p == 'P4947' else [])
        self.assertEqual(self.path.read_bytes(), self.original)
        refresh(self.path, lambda p: [(1, 11), (1, 12), (2, 31), (2, 32)])
        self.assertEqual(self.path.read_bytes(), self.original)
