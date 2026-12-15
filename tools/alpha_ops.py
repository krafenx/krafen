"""Run from an isolated Git checkout with python -m tools.alpha_ops."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from krafen_app import config
from tools.backup_member_pair import create_snapshot, DATABASES
from tools.restore_member_pair import restore_snapshot


def revision(root, *, require_clean=True):
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=root, text=True).strip()
    if git("branch", "--show-current") != "feature/multiuser":
        raise ValueError("Wrong alpha checkout")
    if require_clean and git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Modified tracked files in alpha checkout")
    return git("rev-parse", "HEAD")


def check(root):
    data, backup = config.validate_alpha(root)
    settings = config.load_settings(root)
    if not settings.admin_password:
        raise ValueError("Set a dedicated alpha ADMIN_PASSWORD")
    origin = urlsplit(settings.public_origin)
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.hostname.endswith(".invalid")):
        raise ValueError("Set the alpha HTTPS PUBLIC_ORIGIN")
    if settings.host not in {"127.0.0.1", "::1"}:
        raise ValueError("Alpha must bind to loopback behind the HTTPS proxy")
    return data, backup


def drill(snapshot, backup, project):
    start = time.monotonic()
    with tempfile.TemporaryDirectory(dir=backup, prefix=".restore-test-") as temp:
        restore_snapshot(snapshot, Path(temp) / "data", project)
    return round(time.monotonic() - start, 3)


def run(action, project=config.ROOT):
    data, backup = check(project)
    sha = revision(project, require_clean=action == "check")
    report = {"branch": "feature/multiuser", "sha": sha, "auto_update": False,
              "action": action, "time": datetime.now(timezone.utc).isoformat()}
    if action == "check":
        return report
    if not (backup / ".krafen-backups").is_file():
        raise ValueError("Backup volume marker missing")
    size = sum((data / name).stat().st_size for name in DATABASES)
    report.update(db_bytes=size, data_free=shutil.disk_usage(data).free,
                  backup_free=shutil.disk_usage(backup).free)
    if action == "backup":
        snapshot = create_snapshot(data, backup, project)
    else:
        snapshots = sorted(p for p in backup.glob("members-????????T??????Z")
                           if p.is_dir() and not p.is_symlink())
        if not snapshots:
            raise ValueError("No snapshots")
        snapshot = snapshots[-1]
        stamp = datetime.strptime(snapshot.name, "members-%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        if not 0 <= age <= 26 * 3600:
            raise ValueError("Snapshot missing or stale")
    report.update(snapshot=snapshot.name, restore_seconds=drill(snapshot, backup, project))
    if action == "backup":
        record = snapshot / "release.json"
        record.write_text(json.dumps(report) + "\n", encoding="utf8")
        record.chmod(0o600)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "backup", "verify"))
    print(json.dumps(run(parser.parse_args().action)))
