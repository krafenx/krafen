"""Commit the revision last. Keep enough state for recovery across process exits."""
import hashlib
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from tempfile import mkstemp


def needs_restart(names):
    return any(name == "_redirects" or (name.endswith(".py") and
               ("/" not in name or name.startswith(("krafen_app/", "recorder/"))))
               for name in names)


def _replace(target, data):
    if data is None:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = mkstemp(dir=target.parent, prefix=".upd-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if target.exists():
            os.chmod(name, target.stat().st_mode)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def _digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _read(path):
    return path.read_bytes() if path.exists() else None


def _managed(name):
    parts = name.split("/")
    if any(not p or p.startswith(".") or "\\" in p or ":" in p for p in parts):
        return False
    if len(parts) > 1 and parts[0] not in {"krafen_app", "danonsha", "recorder", "scripts", "tests", "images", "fonts"}:
        return False
    return (name not in {"server.py", "config.py", "krafen_app/config.py", "krafen_app/services/release_service.py"}
            and Path(name).suffix.lower() in {".py", ".js", ".cjs", ".css", ".html", ".woff2", ".webp", ".png", ".jpg", ".svg"})


def _target(root, name):
    path = root / name
    if not name or path.resolve() != path or not path.is_relative_to(root) or path == root:
        raise ValueError("invalid release path")
    return path


def plan_removals(root, marker, hashes, changes):
    """Only retire unchanged code/assets tracked by a prior successful release."""
    manifest = marker.with_name(".update_files.json")
    previous = json.loads(manifest.read_bytes()) if manifest.is_file() else {}
    current = {name: digest for name, digest in hashes.items() if _managed(name)}
    removed = []
    live = {root / name for name in current}
    for name in previous.keys() - current.keys():
        if not _managed(name):
            continue
        path = root / name
        if not path.is_relative_to(root) or path in live or path.resolve() != path or path in changes or not path.is_file():
            continue
        if _digest(path.read_bytes()) == previous[name]:
            changes[path] = None
            removed.append(name)
    data = json.dumps(current, sort_keys=True).encode()
    if data != _read(manifest):
        changes[manifest] = data
    return sorted(removed)


def _checkpoint(root, marker, pending):
    journal = marker.with_name(".update_pending.zip")
    if journal.exists():
        raise RuntimeError("interrupted release needs recovery")
    buf = io.BytesIO()
    records = []
    with zipfile.ZipFile(buf, "w") as archive:
        for path, data in pending.items():
            name = path.name if path in (marker, marker.with_name(".update_files.json")) else path.relative_to(root).as_posix()
            old = _read(path)
            if old is not None:
                archive.writestr(str(len(records)), old)
            records.append([name, _digest(old), _digest(data)])
        archive.writestr("records", json.dumps(records))
    _replace(journal, buf.getvalue())
    return journal


def recover(root, marker):
    journal = marker.with_name(".update_pending.zip")
    if not journal.is_file():
        return False
    with zipfile.ZipFile(journal) as archive:
        records = json.loads(archive.read("records"))
        for i in reversed(range(len(records))):
            name, before, after = records[i]
            if name in (marker.name, ".update_files.json"):
                path = marker.with_name(name)
            else:
                path = _target(root, name)
            digest = _digest(_read(path))
            if digest == before:
                continue
            if digest != after:
                raise RuntimeError(f"locally modified during update: {name}")
            old = archive.read(str(i)) if before is not None else None
            if _digest(old) != before:
                raise ValueError("invalid release checkpoint")
            _replace(path, old)
    journal.unlink()
    return True


def recover_startup(module, root, marker):
    # A CLI status check or an import must never undo a running installation.
    if module == "__main__" and sys.argv[1:] in ([], ["--background"]):
        if recover(root, marker):
            os.execv(sys.executable, [sys.executable, *sys.argv])


def install(changes, marker, sha, *, root=None):
    root = root or marker.parent
    pending = dict(changes)
    for path, data in pending.items():
        if data is not None and path.suffix == ".py":
            compile(data, str(path), "exec")
    if sha or marker.exists():
        pending[marker] = ((sha or "") + "\n").encode()
    if not pending:
        return
    journal = _checkpoint(root, marker, pending)
    try:
        for path, data in pending.items():
            _replace(path, data)
        journal.unlink()
    except Exception:
        recover(root, marker)
        raise
