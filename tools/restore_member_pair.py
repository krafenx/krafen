#!/usr/bin/env python3
"""Verify and restore a paired auth.db + krafen.db snapshot to a new data dir."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
import tempfile
from pathlib import Path

DATABASES = ("auth.db", "krafen.db")


def _sha256(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _verify_database(path: Path) -> None:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise sqlite3.DatabaseError(f"Integrity check failed for {path.name}: {result}")


def restore_snapshot(snapshot_dir: Path, target_data_dir: Path, project_root: Path) -> Path:
    source = snapshot_dir.resolve(strict=True)
    target = target_data_dir.absolute()
    project = project_root.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("SNAPSHOT_DIR must be a directory")
    if source == project or project in source.parents:
        raise ValueError("SNAPSHOT_DIR must be outside the repository")
    if target.exists():
        raise FileExistsError(f"Restore target already exists: {target}")
    target_parent = target.parent.resolve(strict=True)
    target = target_parent / target.name
    if target == project or project in target.parents:
        raise ValueError("Restore target must be outside the repository")
    if target == source or source in target.parents or target in source.parents:
        raise ValueError("Snapshot and restore target must not overlap")

    manifest_path = source / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Unsafe snapshot manifest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid manifest")
    listed = manifest.get("files")
    if not isinstance(listed, dict) or set(listed) != set(DATABASES):
        raise ValueError("Snapshot manifest must list exactly auth.db and krafen.db")
    for name in DATABASES:
        path = source / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing or unsafe database file: {name}")
        item = listed[name]
        if not isinstance(item, dict) or path.stat().st_size != item.get("bytes"):
            raise ValueError(f"Size mismatch for {name}")
        with path.open("rb") as stream:
            digest = _sha256(stream)
        if digest != item.get("sha256"):
            raise ValueError(f"SHA-256 mismatch for {name}")
        _verify_database(path)

    stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target_parent))
    os.chmod(stage, 0o700)
    try:
        for name in DATABASES:
            out = stage / name
            shutil.copyfile(source / name, out)
            os.chmod(out, 0o600)
            with out.open("rb") as stream:
                if _sha256(stream) != listed[name]["sha256"]:
                    raise ValueError(f"Restored hash mismatch for {name}")
            _verify_database(out)
        os.replace(stage, target)
        return target
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot_dir", type=Path)
    parser.add_argument("target_data_dir", type=Path)
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        restored = restore_snapshot(args.snapshot_dir, args.target_data_dir, args.project_root)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Restore failed: {exc}\n")
    print(f"Verified paired databases restored to new directory: {restored}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
