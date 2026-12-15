from __future__ import annotations

import sqlite3
import unittest

from types import SimpleNamespace

from krafen_app.core.member_metrics import MemberMetrics
from krafen_app.routes.analytics import external_provider_for_request


class MemberMetricsTests(unittest.TestCase):
    def test_provider_http_statuses_and_p95_are_bucketed_without_url_data(self) -> None:
        metrics = MemberMetrics(sample_limit=5)
        metrics.record_provider("spotify", 25, 200)
        metrics.record_provider("spotify", 95, 503)
        report = metrics.snapshot()["provider:spotify"]
        self.assertEqual(report["total"], 2)
        self.assertEqual(report["http_5xx"], 1)
        self.assertEqual(report["rate_limited"], 0)
        self.assertEqual(report["p95_ms"], 95)
        self.assertEqual(external_provider_for_request(
            SimpleNamespace(url=SimpleNamespace(path="/api/search"), query_params={"type": "anime"})
        ), "shikimori")
        self.assertEqual(external_provider_for_request(
            SimpleNamespace(url=SimpleNamespace(path="/api/twitch"), query_params={})
        ), "twitch")
        self.assertIsNone(external_provider_for_request(
            SimpleNamespace(url=SimpleNamespace(path="/api/members/me"), query_params={})
        ))

    def test_counts_errors_conflicts_and_busy_without_storing_user_data(self) -> None:
        metrics = MemberMetrics(sample_limit=3)
        metrics.record("write", 10)
        metrics.record("write", 20, outcome="conflict")
        metrics.record("write", 30, outcome="error", error=sqlite3.OperationalError("database is locked"))
        metrics.record("write", 100)
        report = metrics.snapshot()["write"]
        self.assertEqual(report["total"], 4)
        self.assertEqual(report["conflict"], 1)
        self.assertEqual(report["error"], 1)
        self.assertEqual(report["sqlite_busy"], 1)
        self.assertEqual(report["recent_samples"], 3)
        self.assertEqual(report["p95_ms"], 100)
        self.assertNotIn("username", report)


if __name__ == "__main__":
    unittest.main()
