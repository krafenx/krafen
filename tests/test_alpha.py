import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from krafen_app import config
from tools import alpha_ops
from tools import backup_member_pair as pair


class AlphaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "app"
        self.data = root / "data"
        self.backup = root / "backup"
        for p in (self.project, self.data, self.backup):
            p.mkdir()
        (self.data / ".krafen-alpha").touch()
        (self.backup / ".krafen-backups").touch()
        sample = config.ROOT / "deploy/alpha/alpha.env.example"
        values = dict(line.split("=", 1) for line in sample.read_text().splitlines() if "=" in line)
        values.update(DATA_DIR=str(self.data), BACKUP_DIR=str(self.backup),
                      PRODUCTION_DATA_DIR=str(root / "production"),
                      PUBLIC_ORIGIN="https://alpha.example.org", ADMIN_PASSWORD="test-only-password")
        self.env = patch.dict(os.environ, values)
        self.env.start()
        self.addCleanup(self.env.stop)

    def seed(self):
        for name in pair.DATABASES:
            with closing(sqlite3.connect(self.data / name)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE sample (n)")
                db.execute("INSERT INTO sample VALUES (1)")

    def test_does_not_load_root_dotenv(self):
        (self.project / ".env").write_text("ALPHA_LEAK_TEST=production\nKRAFEN_AUTO_UPDATE=1\n")
        settings = config.load_settings(self.project)
        self.assertNotIn("ALPHA_LEAK_TEST", os.environ)
        self.assertFalse(settings.dotenv_values)
        self.assertEqual(settings.auto_update_branch, "feature/multiuser")

    def test_rejects_unsafe_configuration(self):
        for key, value in [("AUTO_UPDATE_BRANCH", "main"), ("KRAFEN_AUTO_UPDATE", "1"),
                           ("RECORDER", "1"), ("ENV_SYNC", "1"), ("HOST", "0.0.0.0"),
                           ("PUBLIC_ORIGIN", "https://alpha.example.invalid"),
                           ("ADMIN_PASSWORD", ""), ("DATA_DIR", "data"),
                           ("BACKUP_DIR", str(self.data)), ("PRODUCTION_DATA_DIR", str(self.data))]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                alpha_ops.check(self.project)
        (self.data / "auth.db").touch()
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            config.load_settings(self.project)

    def test_pair_pins_readers_before_concurrent_write(self):
        self.seed()
        original = pair._pin_pair

        def write_after_pin(source, readers):
            frozen = original(source, readers)
            for name in pair.DATABASES:
                with closing(sqlite3.connect(source / name, timeout=1)) as db, db:
                    db.execute("UPDATE sample SET n=2")
            return frozen

        with patch.object(pair, "_pin_pair", write_after_pin):
            snapshot = pair.create_snapshot(self.data, self.backup, self.project)
        for name in pair.DATABASES:
            with closing(sqlite3.connect(snapshot / name)) as db:
                self.assertEqual(db.execute("SELECT n FROM sample").fetchone()[0], 1)
            with closing(sqlite3.connect(self.data / name)) as db:
                self.assertEqual(db.execute("SELECT n FROM sample").fetchone()[0], 2)

    def test_busy_database_aborts_without_publishing(self):
        self.seed()
        with closing(sqlite3.connect(self.data / "krafen.db")) as db:
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                pair.create_snapshot(self.data, self.backup, self.project)
        self.assertEqual(list(self.backup.glob("*members-*")), [])

    @patch.object(alpha_ops, "revision", return_value="a" * 40)
    def test_schedule_and_restore(self, _revision):
        self.seed()
        result = alpha_ops.run("backup", self.project)
        snapshot = self.backup / result["snapshot"]
        self.assertEqual(json.loads((snapshot / "release.json").read_text()), result)
        self.assertEqual(alpha_ops.run("verify", self.project)["snapshot"], snapshot.name)
        self.assertFalse(list(self.backup.glob(".restore-test-*")))
        snapshot.rename(self.backup / "members-20200101T000000Z")
        with self.assertRaisesRegex(ValueError, "stale"):
            alpha_ops.run("verify", self.project)

    def test_alpha_server(self):
        script = """
import server
from fastapi.testclient import TestClient
assert not server.is_auto_update_enabled()
assert server._is_protected_update_path('data/krafen.db', server.DATA_DIR / 'krafen.db')
assert server.perform_github_update(force=True)['error'] == 'alpha_pinned_release'
with TestClient(server.app) as client:
    assert client.get('/api/health').status_code == 200
    assert client.get('/dashboard').status_code == 200
    assert client.get('/api/members/invites').status_code in (401,403)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=config.ROOT,
                                capture_output=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr[-900:])
        for name in pair.DATABASES:
            self.assertTrue((self.data / name).is_file())
