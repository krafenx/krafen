"""Backup/recovery smoke tests for the paired multi-user databases."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path

from tools.backup_member_pair import create_snapshot
from tools.restore_member_pair import restore_snapshot
from krafen_app.repositories.member_repository import init_schema as init_member_schema


class MemberPairBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.project = root / "project"
        self.data = self.project / "data"
        self.backups = root / "encrypted-volume"
        self.data.mkdir(parents=True)
        self.backups.mkdir()
        for name, label in (("auth.db", "member"), ("krafen.db", "collection")):
            with closing(sqlite3.connect(self.data / name)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                db.execute("INSERT INTO sample VALUES (?)", (label,))

    def test_snapshot_contains_verified_pair_and_manifest(self) -> None:
        output = create_snapshot(self.data, self.backups, self.project)
        self.assertTrue((output / "auth.db").is_file())
        self.assertTrue((output / "krafen.db").is_file())
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["files"]), {"auth.db", "krafen.db"})
        for name, label in (("auth.db", "member"), ("krafen.db", "collection")):
            path = output / name
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), manifest["files"][name]["sha256"])
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("SELECT value FROM sample").fetchone()[0], label)
        # Windows uses inherited ACLs, not POSIX permission bits.
        if os.name == "posix":
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            self.assertEqual((output / "auth.db").stat().st_mode & 0o777, 0o600)

    def test_restore_roundtrip_to_new_data_directory(self) -> None:
        snapshot = create_snapshot(self.data, self.backups, self.project)
        restore_parent = self.backups.parent / "restore-area"
        restore_parent.mkdir()
        restored = restore_snapshot(snapshot, restore_parent / "restored-data", self.project)
        self.assertEqual({path.name for path in restored.iterdir()}, {"auth.db", "krafen.db"})
        for name in ("auth.db", "krafen.db"):
            with closing(sqlite3.connect(restored / name)) as db, db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        if os.name == "posix":
            self.assertEqual(restored.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            restore_snapshot(snapshot, restored, self.project)

    def test_restore_rejects_tampering_without_publishing_partial_data(self) -> None:
        snapshot = create_snapshot(self.data, self.backups, self.project)
        (snapshot / "auth.db").write_bytes(b"tampered")
        restore_parent = self.backups.parent / "restore-area"
        restore_parent.mkdir()
        target = restore_parent / "restored-data"
        with self.assertRaisesRegex(ValueError, "Size mismatch|SHA-256 mismatch"):
            restore_snapshot(snapshot, target, self.project)
        self.assertFalse(target.exists())
        self.assertEqual(list(restore_parent.iterdir()), [])

    def test_member_invite_schema_migrates_existing_rows(self) -> None:
        path = self.data / "legacy-auth.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE members (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL, bio TEXT NOT NULL DEFAULT '', public INTEGER NOT NULL DEFAULT 0, salt BLOB NOT NULL, password_hash BLOB NOT NULL)")
            db.execute("CREATE TABLE member_invites (digest BLOB PRIMARY KEY, expires INTEGER NOT NULL)")
            db.execute("INSERT INTO member_invites VALUES (?,?)", (b"old-digest", 1800000000))
            init_member_schema(db)
            row = db.execute("SELECT created_at, used_at, revoked_at FROM member_invites").fetchone()
            self.assertEqual(tuple(row), (1799827200, None, None))
            columns = {item[1] for item in db.execute("PRAGMA table_info(members)")}
            self.assertIn("collection_key", columns)

    def test_refuses_partial_pair_and_cleans_temporary_output(self) -> None:
        (self.data / "auth.db").unlink()
        with self.assertRaises(FileNotFoundError):
            create_snapshot(self.data, self.backups, self.project)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_refuses_repository_destination(self) -> None:
        with self.assertRaisesRegex(ValueError, "outside the repository"):
            create_snapshot(self.data, self.project, self.project)


if __name__ == "__main__":
    unittest.main()
