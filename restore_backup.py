"""Restore a full archive into a NEW directory without touching a running server."""
import argparse
from pathlib import Path

from krafen_app.services.backup_service import BackupService, BackupValidationError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path, help="New directory for the restored copy")
    args = parser.parse_args()
    try:
        entries = BackupService.restore_from_zip(args.archive.read_bytes(), target_root=args.destination)
    except (OSError, BackupValidationError) as error:
        parser.exit(1, f"Restore failed: {error}\n")
    print(f"Restored {len(entries)} files, both SQLite checks passed: {args.destination}")


if __name__ == "__main__":
    main()
