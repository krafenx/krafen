#!/usr/bin/env python3
"""Create a verified, permission-restricted snapshot of auth.db + krafen.db.

Choose an encrypted destination outside the repository and DATA_DIR. This tool does not encrypt the snapshot.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DATABASES = ("auth.db", "krafen.db")


def _sha256(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _pin_pair(source: Path, readers: ExitStack) -> dict[str, sqlite3.Connection]:
    """Hold writer reservations only until both read transactions have started."""
    pinned = {}
    with ExitStack() as writers:
        for name in DATABASES:
            path = source / name
            if path.is_symlink() or not path.is_file():
                raise FileNotFoundError(f"Missing or unsafe database: {path}")
            uri = path.as_uri()
            writer = writers.enter_context(closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=2)))
            writer.execute("BEGIN IMMEDIATE")
            reader = readers.enter_context(closing(sqlite3.connect(uri + "?mode=ro", uri=True, timeout=2)))
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            pinned[name] = reader
    return pinned


def create_snapshot(data_dir: Path, backup_root: Path, project_root: Path) -> Path:
    source = data_dir.resolve(strict=True)
    destination = backup_root.resolve(strict=True)
    project = project_root.resolve(strict=True)
    if not source.is_dir() or not destination.is_dir():
        raise ValueError("DATA_DIR and BACKUP_DIR must be directories")
    if destination == project or project in destination.parents:
        raise ValueError("BACKUP_DIR must be outside the repository")
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError("DATA_DIR and BACKUP_DIR must not overlap")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    final = destination / f"members-{stamp}"
    if final.exists():
        raise FileExistsError(final)
    temp = Path(tempfile.mkdtemp(prefix=".members-partial-", dir=destination))
    os.chmod(temp, 0o700)
    try:
        manifest: dict[str, object] = {"created_utc": stamp, "files": {}}
        files: dict[str, dict[str, object]] = {}
        with ExitStack() as readers:
            pinned = _pin_pair(source, readers)
            for name, db_in in pinned.items():
                dst = temp / name
                with closing(sqlite3.connect(dst)) as db_out:
                    db_in.backup(db_out)
                    db_out.execute("PRAGMA journal_mode=DELETE")
                    check = db_out.execute("PRAGMA integrity_check").fetchone()[0]
                    if check != "ok":
                        raise sqlite3.DatabaseError(f"Snapshot integrity check failed for {name}: {check}")
                os.chmod(dst, 0o600)
                with dst.open("rb") as stream:
                    files[name] = {"bytes": dst.stat().st_size, "sha256": _sha256(stream)}
        manifest["files"] = files
        info = temp / "manifest.json"
        info.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.chmod(info, 0o600)
        os.replace(temp, final)
        return final
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DATA_DIR", "data")))
    parser.add_argument("--backup-dir", type=Path, default=Path(os.environ["BACKUP_DIR"]) if os.environ.get("BACKUP_DIR") else None)
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if args.backup_dir is None:
        parser.error("--backup-dir or BACKUP_DIR is required")
    try:
        result = create_snapshot(args.data_dir, args.backup_dir, args.project_root)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Snapshot failed: {exc}\n")
    print(f"Verified paired snapshot: {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
