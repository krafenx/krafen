import io
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from krafen_app.services.backup_service import BackupService, BackupBuildError, BackupValidationError


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "site"
        self.root.mkdir()
        (self.root / "index.html").write_text("ok")
        self.db = self.root / "data/krafen.db"
        self.db.parent.mkdir()
        self.analytics = self.db.with_name("analytics.db")
        for path in (self.db, self.analytics):
            with closing(sqlite3.connect(path)) as con:
                con.execute("CREATE TABLE sample(val BLOB)")
                con.execute("INSERT INTO sample VALUES (42)")
                con.commit()
        self.kv = {}
        self.post = Mock()
        self.now = 1800000000
        self.service = BackupService(
            root_dir=self.root, db_path_provider=self.db, analytics_db_path_provider=self.analytics,
            img_cache_dir_provider=self.root / "images_cache", collections_service=Mock(),
            kv_repo=Mock(get=self.kv.get, set=self.kv.__setitem__), http_post=self.post,
            tg_bot_token_provider=lambda: "fixture", tg_chat_id_provider=lambda: "fixture",
            tg_backup_daily_provider=lambda: True, now_fn=lambda: self.now,
        )

    def test_font_assets_survive_restore(self):
        assets = {
            "fonts.css": b'@font-face { src: url("/fonts/example.woff2"); }',
            "fonts/example.woff2": b"wOF2-test",
            "fonts/example-LICENSE.txt": b"license",
        }
        (self.root / "fonts").mkdir()
        for name, content in assets.items():
            (self.root / name).write_bytes(content)
        archive = self.service.build_full_server_backup_zip()
        dest = self.root.parent / "restored-fonts"
        self.service.restore_from_zip(archive, target_root=dest)
        for name, content in assets.items():
            self.assertEqual((dest / name).read_bytes(), content)

    def test_roundtrip(self):
        for size in (29, 30, 31):
            with self.subTest(mib=size), closing(sqlite3.connect(self.db)) as con:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("DELETE FROM sample")
                con.execute("INSERT INTO sample VALUES (zeroblob(?))", (size * 1024**2,))
                con.commit()
                archive = self.service.build_full_server_backup_zip()
                dest = self.root.parent / str(size)
                self.service.restore_from_zip(archive, target_root=dest)
                for source in (self.db, self.analytics):
                    with closing(sqlite3.connect(dest / "data" / source.name)) as restored:
                        self.assertEqual(restored.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 1)
                        if source == self.db:
                            self.assertEqual(restored.execute("SELECT length(val) FROM sample").fetchone()[0], size * 1024**2)
                        else:
                            self.assertEqual(restored.execute("SELECT val FROM sample").fetchone()[0], 42)
                with self.assertRaisesRegex(BackupValidationError, "restore_target_exists"):
                    self.service.restore_from_zip(archive, target_root=dest)

    def test_incomplete_or_corrupt_never_published(self):
        for corrupt in (True, False):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.write(self.db, "data/krafen.db")
                if corrupt:
                    z.writestr("data/analytics.db", b"broken")
            dest = self.root.parent / "restored"
            with self.assertRaises(BackupValidationError):
                self.service.restore_from_zip(buf.getvalue(), target_root=dest)
            self.assertFalse(dest.exists())

    def test_build_errors_prevent_upload(self):
        with patch("krafen_app.services.backup_service.MAX_TOTAL", 10000):
            self.assertEqual(self.service.send_telegram_backup_zip(), (False, "backup_too_large"))
        self.analytics.write_bytes(b"broken")
        with self.assertRaises(BackupBuildError):
            self.service.build_full_server_backup_zip()
        self.analytics.unlink()
        self.assertEqual(self.service.send_telegram_backup_zip(), (False, "backup_database_missing"))
        self.post.assert_not_called()
        self.assertFalse(self.analytics.exists())

    def test_retry_limit_and_next_day(self):
        with patch.object(self.service, "send_telegram_backup_zip", return_value=(False, "offline")) as send:
            for delta in (0, 300, 900, 3600, 30):
                self.now += delta
                self.service._daily_backup_tick()
            self.assertEqual(send.call_count, 4)
            self.now += 86400
            self.service._daily_backup_tick()
            self.assertEqual(send.call_count, 5)

    def test_catch_up_and_retries(self):
        with patch.object(self.service, "send_telegram_backup_zip", side_effect=[(False, "offline"), (True, "ok")]) as send:
            self.service._daily_backup_tick()
            self.now += 299
            self.service._daily_backup_tick()
            self.assertEqual(send.call_count, 1)
            self.now += 1
            self.service._daily_backup_tick()
            self.service._daily_backup_tick()
            self.assertEqual(send.call_count, 2)
            self.assertIn("last_tg_backup_msk_day", self.kv)
