import io
import os
import zipfile
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from krafen_app.services.release_service import install, needs_restart, recover


class ReleaseTests(unittest.TestCase):
    def test_shell_versions(self):
        root = Path(__file__).resolve().parents[1]
        worker = (root / "sw.js").read_text("utf8")
        version = re.search(r"krafen-v(\d+)", worker)[1]
        for path in [*root.glob("*.html"), *root.glob("danonsha/*.html"), root / "app.js", root / "sw.js"]:
            for asset, actual in re.findall(r"(/[\w-]+\.(?:js|css))\?v=(\d+)", path.read_text("utf8")):
                self.assertEqual(actual, version, path)
                self.assertIn(f"{asset}?v={actual}", worker, path)

    def test_module(self):
        self.assertTrue(needs_restart(["krafen_app/routes/admin.py"]))
        self.assertFalse(needs_restart(["index.html"]))

    def test_updates_retire_only_tracked_unchanged_files_and_allow_retry(self):
        import server
        def release(**files):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                for path in ("server.py", "index.html", "krafen_app/services/release_service.py"):
                    archive.writestr("build/" + path, b"# test")
                for path, data in files.items():
                    archive.writestr("build/" + path, data)
            return buf.getvalue()

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data = root / "data"
            data.mkdir()
            marker = data / ".update_sha"
            local = {".env": "local", "data/krafen.db": "live", "data/user.json": "user", "custom.js": "local"}
            for name, value in local.items():
                (root / name).write_text(value)
            with (
                patch.object(server, "ROOT", root),
                patch.object(server, "UPDATE_SHA_PATH", marker),
                patch.object(server, "_fetch_remote_branch_sha", return_value=("one", "")) as branch,
                patch.object(server, "_download_github_zip") as download,
            ):
                download.return_value = release(**{"krafen_app/old.py": "v=1", "edited.js": "a",
                                                   "data/krafen.db": "seed", ".env": "ignored"})
                self.assertTrue(server.perform_github_update()["ok"])
                (root / "edited.js").write_text("personal")
                branch.return_value = ("two", "")
                download.return_value = release(**{"krafen_app/new.py": "v=2"})
                replace = os.replace
                def interrupt(src, dst):
                    if dst == marker:
                        raise KeyboardInterrupt
                    replace(src, dst)
                with patch("os.replace", interrupt), self.assertRaises(KeyboardInterrupt):
                    server.perform_github_update()
                self.assertTrue(recover(root, marker))
                self.assertFalse(recover(root, marker))
                self.assertEqual(marker.read_text().strip(), "one")
                self.assertEqual((root / "krafen_app/old.py").read_text(), "v=1")
                self.assertFalse((root / "krafen_app/new.py").exists())
                result = server.perform_github_update()
                self.assertTrue(result["server_changed"])
                self.assertIn("krafen_app/old.py", result["updated"])
                self.assertFalse((root / "krafen_app/old.py").exists())
                self.assertEqual((root / "edited.js").read_text(), "personal")
                self.assertEqual(marker.read_text().strip(), "two")
                for name, value in local.items():
                    self.assertEqual((root / name).read_text(), value)

    def test_install(self):
        with TemporaryDirectory() as folder:
            a, b, marker = [Path(folder)/n for n in ("a.py", "b", "sha")]
            a.write_bytes(b"x=1")
            marker.write_bytes(b"old")
            with self.assertRaises(SyntaxError):
                install({b:b"new", a:b"def !"}, marker, "new")
            self.assertFalse(b.exists())
            replace = os.replace
            for fail in (b, marker):
                def faulty(src, dest):
                    if dest == fail:
                        raise OSError("test")
                    replace(src, dest)
                with patch("os.replace", faulty), self.assertRaises(OSError):
                    install({a:b"x=2", b:b"new"}, marker, "new")
                self.assertEqual(a.read_bytes(), b"x=1")
                self.assertFalse(b.exists())
                self.assertEqual(marker.read_bytes(), b"old")
            install({a:b"x=2"}, marker, "new")
            self.assertEqual(marker.read_text().strip(), "new")
            self.assertEqual(a.read_bytes(), b"x=2")
