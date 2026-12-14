"""Stage a release before replacing files. Commit the revision last."""
import os
from pathlib import Path
from tempfile import mkstemp


def needs_restart(names):
    return any(name == "_redirects" or (name.endswith(".py") and
               ("/" not in name or name.startswith(("krafen_app/", "recorder/"))))
               for name in names)


def _replace(target, data):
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


def install(changes, marker, sha):
    pending = dict(changes)
    for path, data in pending.items():
        if path.suffix == ".py":
            compile(data, str(path), "exec")
    if sha or marker.exists():
        pending[marker] = ((sha or "") + "\n").encode()
    originals = {p: p.read_bytes() if p.exists() else None for p in pending}
    applied = []
    try:
        for path, data in pending.items():
            _replace(path, data)
            applied.append(path)
    except Exception as cause:
        failed = []
        for path in reversed(applied):
            try:
                if originals[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    _replace(path, originals[path])
            except OSError:
                failed.append(str(path))
        if failed:
            raise RuntimeError(f"rollback failed: {failed}") from cause
        raise
