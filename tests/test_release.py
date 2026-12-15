import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from krafen_app.services.release_service import install, needs_restart


class ReleaseTests(unittest.TestCase):
    def test_shell_versions(self):
        root = Path(__file__).resolve().parents[1]
        worker = (root / "sw.js").read_text("utf8")
        version = re.search(r"krafen-v(\d+)", worker)[1]
        for path in [*root.glob("*.html"), *root.glob("danonsha/*.html"), root / "app.js", root / "sw.js"]:
            for asset, actual in re.findall(r"(/[\w-]+\.(?:js|css))\?v=(\d+)", path.read_text("utf8")):
                # The private account script has its own cache-busting version, outside the PWA shell.
                if asset != "/account.js":
                    self.assertEqual(actual, version, path)
                    self.assertIn(f"{asset}?v={actual}", worker, path)

    def test_module(self):
        self.assertTrue(needs_restart(["krafen_app/routes/admin.py"]))
        self.assertFalse(needs_restart(["index.html"]))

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
