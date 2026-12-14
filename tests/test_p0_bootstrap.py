"""Проверки этапа P0: чистый импорт, разделение config/infra и явная инициализация."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class P0BootstrapTests(unittest.TestCase):
    def test_import_has_no_db_dir_or_thread_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "isolated_data"
            record_dir = Path(tmp) / "isolated_vods"
            env = os.environ.copy()
            env["DATA_DIR"] = str(data_dir)
            env["VOD_ENABLED"] = "1"
            env["RECORD_DIR"] = str(record_dir)
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["TWITCH_PUSH_POLL"] = "0"

            script = """
import json, threading
import config, server

report = {
    "data_exists_on_import": server.DATA_DIR.exists(),
    "record_exists_on_import": server.RECORD_DIR.exists(),
    "storage_initialized_on_import": server._storage_initialized,
    "secret_key_on_import": server.SECRET_KEY,
    "threads_on_import": [t.name for t in threading.enumerate()],
    "config_data_dir_matches": str(config.load_settings().data_dir) == str(server.DATA_DIR),
}

server.init_infrastructure(sync_env=False)
report.update({
    "data_exists_after_init": server.DATA_DIR.exists(),
    "record_exists_after_init": server.RECORD_DIR.exists(),
    "db_exists_after_init": server.DB_PATH.is_file(),
    "auth_db_exists_after_init": server.AUTH_DB_PATH.is_file(),
    "analytics_db_exists_after_init": server.ANALYTICS_DB_PATH.is_file(),
    "storage_initialized_after_init": server._storage_initialized,
    "secret_key_len_after_init": len(server.SECRET_KEY),
})
print(json.dumps(report))
"""
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                timeout=45,
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(res.stdout.strip().splitlines()[-1])

            self.assertFalse(data["data_exists_on_import"])
            self.assertFalse(data["record_exists_on_import"])
            self.assertFalse(data["storage_initialized_on_import"])
            self.assertEqual(data["secret_key_on_import"], "")
            self.assertEqual(data["threads_on_import"], ["MainThread"])
            self.assertTrue(data["config_data_dir_matches"])

            self.assertTrue(data["data_exists_after_init"])
            self.assertTrue(data["record_exists_after_init"])
            self.assertTrue(data["db_exists_after_init"])
            self.assertTrue(data["auth_db_exists_after_init"])
            self.assertTrue(data["analytics_db_exists_after_init"])
            self.assertTrue(data["storage_initialized_after_init"])
            self.assertGreater(data["secret_key_len_after_init"], 0)

    def test_asgi_lifespan_initializes_explicitly_and_serves_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "asgi_data"
            record_dir = Path(tmp) / "asgi_vods"
            env = os.environ.copy()
            env["DATA_DIR"] = str(data_dir)
            env["VOD_ENABLED"] = "1"
            env["RECORD_DIR"] = str(record_dir)
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            env["GDRIVE_FOLDER_ID"] = ""
            env["TWITCH_PUSH_POLL"] = "0"
            env["OG_FETCH_REMOTE"] = "0"
            env["IPINFO_TOKEN"] = ""
            env["TELEGRAM_BOT_TOKEN"] = ""

            script = """
import json
from fastapi.testclient import TestClient
import server

assert not server._storage_initialized
with TestClient(server.app, base_url="https://krafen.me") as client:
    assert server._storage_initialized
    h = client.get("/api/health")
    w = client.get("/api/watchlist")
    print(json.dumps({
        "health_code": h.status_code,
        "health_ok": h.json().get("ok"),
        "watchlist_code": w.status_code,
        "has_items": "items" in w.json(),
    }))
"""
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                timeout=45,
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(data["health_code"], 200)
            self.assertTrue(data["health_ok"])
            self.assertEqual(data["watchlist_code"], 200)
            self.assertTrue(data["has_items"])

    def test_single_main_guard_at_bottom_of_server(self) -> None:
        src = (ROOT / "server.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        main_guards = [
            node
            for node in tree.body
            if isinstance(node, ast.If) and "__name__" in ast.unparse(node.test)
        ]
        self.assertEqual(len(main_guards), 1)
        self.assertEqual(main_guards[0], tree.body[-1])

    def test_cli_status_does_not_create_databases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "cli_data"
            env = os.environ.copy()
            env["DATA_DIR"] = str(data_dir)
            env["ENV_SYNC"] = "0"
            env["AUTO_UPDATE"] = "0"
            env["KRAFEN_AUTO_UPDATE"] = "0"
            res = subprocess.run(
                [sys.executable, "server.py", "--status"],
                cwd=str(ROOT),
                env=env,
                timeout=45,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res.returncode, 0)
            self.assertFalse((data_dir / "krafen.db").exists())
            self.assertFalse((data_dir / "auth.db").exists())
            self.assertFalse((data_dir / "analytics.db").exists())


if __name__ == "__main__":
    unittest.main()
