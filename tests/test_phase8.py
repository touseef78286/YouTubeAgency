"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 8."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from engine.manager import AgencyManager
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings
from tests.test_phase4 import _make_landscape_video, _mock_whisper_4s
from tests.test_phase5 import _make_mock_ollama_transport
from tests.test_phase6 import _FakeCreds, _FakeFlow, _FakeInsertRequest, _configure_yt_paths


class _FakeAnalyticsYouTubeService:
    def __init__(self, video_id: str = "yt_stats_888") -> None:
        self._video_id = video_id

    def channels(self):
        class _Channels:
            def list(self, part: str, mine: bool):
                class _Exec:
                    def execute(self):
                        return {"items": [{"id": "UC_888", "snippet": {"title": "Analytics Channel"}}]}

                return _Exec()

        return _Channels()

    def videos(self):
        outer = self

        class _Videos:
            def insert(self, part: str, body: dict, media_body: object):
                return _FakeInsertRequest(outer._video_id)

            def list(self, part: str, id: str):
                class _Exec:
                    def execute(self):
                        return {
                            "items": [
                                {
                                    "id": outer._video_id,
                                    "statistics": {
                                        "viewCount": "1420",
                                        "likeCount": "95",
                                        "commentCount": "12",
                                    },
                                }
                            ]
                        }

                return _Exec()

        return _Videos()


class TestPhase8AnalyticsUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _configure_yt_paths(_build_test_settings(self.tmp_dir), self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        secret_path = Path(self.settings["youtube"]["client_secret_path"])
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_text('{"installed":{"client_id":"x"}}', encoding="utf-8")

        self.video_path = _make_landscape_video(self.tmp_dir / "ana_src.mp4", duration_sec=4.0)
        self.manager = AgencyManager(
            self.settings,
            transcribe_fn=_mock_whisper_4s,
            ai_transport_fn=_make_mock_ollama_transport(),
            youtube_service_factory=lambda _creds: _FakeAnalyticsYouTubeService(),
            youtube_flow_factory=lambda _path, _scopes: _FakeFlow(),
        )

    def tearDown(self) -> None:
        self.manager.close()
        self._tmp.cleanup()

    def test_sync_unauthenticated_and_authenticated_aggregation_insights(self) -> None:
        # Empty DB insights
        recs_empty = self.manager.generate_optimization_insights()["recommendations"]
        self.assertEqual(len(recs_empty), 1)
        self.assertEqual(recs_empty[0]["scope_key"], "getting_started")

        # Create, analyze, clip, metadata, approve, publish
        task = self.manager.create_task(
            {
                "instruction": "Analytics test",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 1,
                "validate_source": True,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner clip",
            }
        )
        self.manager.start_task_analysis(task["id"], sync=True)
        clip_id = self.manager.start_task_clipping(task["id"], sync=True)["clips"][0]["id"]
        self.manager.generate_clip_metadata(clip_id)
        self.manager.approve_clip(clip_id, {"privacy_status": "private"})

        # Connect and publish
        self.manager.connect_youtube()
        self.manager.publish_clip(clip_id, {})

        # Disconnect -> sync handles unauthenticated gracefully without fabricating stats
        self.manager.disconnect_youtube()
        unauth_sync = self.manager.sync_analytics({})
        self.assertEqual(unauth_sync["synced_count"], 0)
        self.assertIn("not connected", unauth_sync["note"].lower())

        # Reconnect -> sync fetches real mocked stats
        self.manager.connect_youtube()
        auth_sync = self.manager.sync_analytics({})
        self.assertEqual(auth_sync["synced_count"], 1)
        self.assertEqual(auth_sync["snapshots"][0]["view_count"], 1420)

        # Summary & breakdowns
        analytics = self.manager.get_analytics()
        self.assertEqual(analytics["summary"]["published_videos"], 1)
        self.assertEqual(analytics["summary"]["total_views"], 1420)
        self.assertEqual(analytics["summary"]["total_likes"], 95)
        self.assertEqual(analytics["summary"]["total_comments"], 12)
        self.assertEqual(analytics["by_niche"][0]["niche"], "Technology content")
        self.assertEqual(analytics["by_niche"][0]["views"], 1420)

        # Optimization insights grounded in real views
        recs = self.manager.generate_optimization_insights()["recommendations"]
        self.assertTrue(any("1420" in r["recommendation_text"] for r in recs))


class TestPhase8HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _configure_yt_paths(_build_test_settings(self.tmp_dir), self.tmp_dir)
        self.manager = AgencyManager(
            self.settings,
            youtube_service_factory=lambda _creds: _FakeAnalyticsYouTubeService(),
            youtube_flow_factory=lambda _path, _scopes: _FakeFlow(),
        )
        self.server = create_server(
            manager=self.manager,
            dashboard_dir=DASHBOARD_DIR,
            host="127.0.0.1",
            port=0,
            quiet=True,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self.manager.close()
        self._tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_analytics_endpoints(self) -> None:
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][7]["status"], "implemented")

        status, ana = self._request("GET", "/api/analytics")
        self.assertEqual(status, 200)
        self.assertEqual(ana["summary"]["total_views"], 0)

        status, sync_res = self._request("POST", "/api/analytics/sync", {})
        self.assertEqual(status, 200)
        self.assertEqual(sync_res["synced_count"], 0)

        status, opt_res = self._request("POST", "/api/analytics/optimize", {})
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(opt_res["recommendations"]), 1)


if __name__ == "__main__":
    unittest.main()
