import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from krafen_app.core.cache import ApiCache
from krafen_app.services.collections_service import CollectionsService


class RegressionTests(unittest.TestCase):
    def test_music_cold_start(self):
        import server
        import time
        from concurrent.futures import ThreadPoolExecutor

        def fetch(*args, **kwargs):
            time.sleep(0.025)
            return mock.Mock(status_code=204)

        with mock.patch.object(server._admin_service, "spotify_playback_enabled", return_value=True), mock.patch.object(server, "_api_cache", ApiCache()), \
                mock.patch.object(server, "rate_limit"), \
                mock.patch.object(server, "get_spotify_access_token", return_value="fixture"), \
                mock.patch.object(server, "_get_spotify_recent_tracks", return_value=[{"name": "Last"}]), \
                mock.patch.object(server.requests, "get", side_effect=fetch) as upstream:
            with ThreadPoolExecutor(20) as pool:
                results = list(pool.map(server.spotify, [None] * 20))
            self.assertEqual([res.status_code for res in results], [200] * 20)
            self.assertEqual(upstream.call_count, 1)

    def test_limit_with_live_keys(self):
        cache = ApiCache()
        for index in range(4000):
            cache.set(str(index), 60, 200, {})
        self.assertEqual(cache.count_active(), 512)
        self.assertIsNone(cache.get("0"))

    def test_stale_read_does_not_replace_committed_revision(self):
        repo = mock.Mock()
        service = CollectionsService(repo)
        repo.update_atomic.return_value = True, {"items": [], "revision": 2}

        def delayed(*args, **kwargs):
            service.update_list_atomic("watchlist", 1, [])
            return {"items": [], "revision": 1}

        repo.get_state.side_effect = delayed
        service.read_list("watchlist")
        self.assertEqual(service.read_list("watchlist")["revision"], 2)

    def test_recorder_disabled(self):
        from recorder import recorder
        with mock.patch.dict(os.environ, {"VOD_ENABLED": "0", "RECORDER": "1"}), \
                mock.patch.object(recorder, "get_live_stream") as live, \
                mock.patch.object(recorder, "_start_vps_heartbeat_thread") as heartbeat:
            recorder.main()
            live.assert_not_called()
            heartbeat.assert_not_called()

    def test_uploads_retry_only_unconfirmed_destinations(self):
        from recorder import recorder as rec
        for first_cloud, first_tg in ((True, False), (False, True), (False, False)):
            with (
                self.subTest(cloud=first_cloud, tg=first_tg),
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(rec, "RECORD_DIR", Path(tmp)),
                mock.patch.object(rec, "_effective_rclone_remote", return_value="mock:"),
                mock.patch.object(rec, "tg_configured", return_value=True),
                mock.patch.object(rec, "notify_vps_vod_ready") as notify,
                mock.patch.object(rec, "upload_to_cloud", side_effect=[first_cloud, True]) as cloud,
                mock.patch.object(rec, "upload_to_telegram", side_effect=[first_tg, True]) as tg,
            ):
                folder = Path(tmp) / "session"
                folder.mkdir()
                video = folder / "video.mp4"
                video.write_bytes(b"fixture")
                ready = folder / "meta.json"
                ready.write_text('{"telegram_pending":true,"cloud_pending":true}')
                rec.sync_pending_uploads()
                state = json.loads(ready.read_text())
                self.assertEqual(state["telegram_pending"], not first_tg)
                self.assertEqual(state["cloud_pending"], not first_cloud)
                self.assertTrue(video.is_file())
                rec.sync_pending_uploads()
                self.assertEqual(cloud.call_count, 1 if first_cloud else 2)
                self.assertEqual(tg.call_count, 1 if first_tg else 2)
                self.assertFalse(folder.exists())
                notify.assert_called_once()

    def test_failed_upload_and_rotation_preserve_recording(self):
        from recorder import recorder as rec
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(rec, "RECORD_DIR", Path(tmp)), \
                mock.patch.object(rec, "_effective_rclone_remote", return_value="mock:"), \
                mock.patch.object(rec, "_resolve_bin", return_value="rclone"), \
                mock.patch.object(rec, "disk_free_gb", return_value=0), \
                mock.patch.object(rec, "notify_vps_vod_ready") as notify, \
                mock.patch.object(rec.subprocess, "run") as run:
            folder = Path(tmp) / "session"
            folder.mkdir()
            (folder / "meta.json").write_text('{"title":"Test"}')
            (folder / "video.mp4").write_bytes(b"fixture")
            run.side_effect = [mock.Mock(returncode=0), mock.Mock(returncode=1)]
            rec.sync_pending_uploads()
            rec.rotate_old_recordings()
            self.assertTrue((folder / "video.mp4").exists())
            self.assertEqual([x.args[0][1] for x in run.call_args_list], ["copy", "check"])
            notify.assert_not_called()
            run.side_effect = [mock.Mock(returncode=0), mock.Mock(returncode=0)]
            rec.sync_pending_uploads()
            self.assertFalse(folder.exists())
            notify.assert_called_once_with("session", "Test")
