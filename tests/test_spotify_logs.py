import logging
import tempfile
import unittest
from pathlib import Path

from uvicorn.logging import AccessFormatter

from server import _mask_spotify_logs, _spotify_access_filter


class SpotifyLogTests(unittest.TestCase):
    def test_access_formatter(self):
        fmt = AccessFormatter('%(request_line)s %(status_code)s', use_colors=False)
        for path in ('/api/spotify/callback', '/api/spotify/callback/', '/api/other'):
            url = path + '?state=example&code=test%2Bcode&code=again'
            args = ('client', 'GET', url, '1.1', 303)
            record = logging.LogRecord('uvicorn.access', 20, '', 0, '%s - "%s %s HTTP/%s" %d', args, None)
            self.assertTrue(_spotify_access_filter(record))
            expected = url if path == '/api/other' else path + '?[REDACTED]'
            self.assertIn(f'GET {expected} HTTP/1.1 303', fmt.format(record))
            self.assertEqual(args[2], url)

    def test_existing_logs(self):
        query = b'state=example&code=secret'
        line = b'GET /api/spotify/callback?' + query + b' HTTP/1.1 303\r\n'
        original = line + b'GET /other?code=keep HTTP/1.1 200\n' + line
        with tempfile.TemporaryDirectory() as directory:
            files = [Path(directory) / name for name in ('server.log', 'server.log.old')]
            for path in files:
                path.write_bytes(original)
            for _ in range(2):
                _mask_spotify_logs(Path(directory))
                for path in files:
                    self.assertEqual(path.read_bytes(), original.replace(query, b'*' * len(query)))
