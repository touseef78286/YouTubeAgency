"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 6."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from agents.publisher import PublishValidationError
from engine.manager import AgencyManager
from integrations.youtube import YouTubeConfigError
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings
from tests.test_phase4 import _make_landscape_video, _mock_whisper_4s
from tests.test_phase5 import _make_mock_ollama_transport


class _FakeCreds:
    valid = True
    expired = False
    refresh_token = "SECRET_REFRESH_TOKEN_VALUE"

    def to_json(self) -> str:
        return json.dumps(
            {
                "token": "SECRET_ACCESS_TOKEN_VALUE",
                "refresh_token": "SECRET_REFRESH_TOKEN_VALUE",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "fake-client-id",
                "client_secret": "SECRET_CLIENT_SECRET",
                "scopes": ["https://www.googleapis.com/auth/youtube.upload"],
                "expiry": "2099-01-01T00:00:00Z",
            }
        )


class _FakeFlow:
    def run_local_server(self, port: int = 0) -> _FakeCreds:
        return _FakeCreds()


class _FakeInsertRequest:
    def __init__(self, video_id: str) -> None:
        self._video_id = video_id

    def next_chunk(self):
        return None, {"id": self._video_id}


class _FakeYouTubeService:
    def __init__(self, video_id: str = "ytShort12345") -> None:
        self._video_id = video_id
        self.insert_calls: list[dict] = []

    def channels(self):
        class _Channels:
            def list(self, part: str, mine: bool):
                class _Exec:
                    def execute(self):
                        return {
                            "items": [
                                {
                                    "id": "UC_TEST_CHANNEL_01",
                                    "snippet": {"title": "Owner Test Channel"},
                                }
                            ]
                        }

                return _Exec()

        return _Channels()

    def videos(self):
        outer = self

        class _Videos:
            def insert(self, part: str, body: dict, media_body: object):
                outer.insert_calls.append({"part": part, "body": body})
                return _FakeInsertRequest(outer._video_id)

        return _Videos()


def _configure_yt_paths(settings: dict, tmp_dir: Path) -> dict:
    settings["youtube"]["client_secret_path"] = str(tmp_dir / "config" / "youtube_client_secret.json")
    settings["youtube"]["token_path"] = str(tmp_dir / "config" / "youtube_token.json")
    return settings


class TestPhase6PublisherUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _configure_yt_paths(_build_test_settings(self.tmp_dir), self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        self.video_path = _make_landscape_video(self.tmp_dir / "pub_src.mp4", duration_sec=4.0)
        self.fake_service = _FakeYouTubeService("yt_unit_999")
        self.manager = AgencyManager(
            self.settings,
            transcribe_fn=_mock_whisper_4s,
            ai_transport_fn=_make_mock_ollama_transport(),
            youtube_service_factory=lambda _creds: self.fake_service,
            youtube_flow_factory=lambda _path, _scopes: _FakeFlow(),
        )

    def tearDown(self) -> None:
        self.manager.close()
        self._tmp.cleanup()

    def test_missing_secret_and_safety_gates(self) -> None:
        # Missing client_secret.json handled gracefully
        st = self.manager.get_youtube_status()
        self.assertFalse(st["client_secret_present"])
        self.assertFalse(st["connected"])
        with self.assertRaises(YouTubeConfigError):
            self.manager.connect_youtube()

        # Write client_secret and connect
        secret_path = Path(self.settings["youtube"]["client_secret_path"])
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_text('{"installed":{"client_id":"x"}}', encoding="utf-8")

        conn_st = self.manager.connect_youtube()
        self.assertTrue(conn_st["connected"])
        self.assertEqual(conn_st["channel_title"], "Owner Test Channel")

        # Create task -> analyze -> clip
        task = self.manager.create_task(
            {
                "instruction": "Publish test short",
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

        # Gate 1: Unapproved clip blocked
        with self.assertRaises(PublishValidationError):
            self.manager.publish_clip(clip_id, {})

        # Approve without metadata -> Gate 3 blocks
        self.manager.approve_clip(clip_id, {"privacy_status": "private"})
        with self.assertRaises(PublishValidationError):
            self.manager.publish_clip(clip_id, {})

        # Generate metadata, but flip source authorization to rejected -> Gate 4 blocks
        self.manager.generate_clip_metadata(clip_id)
        src = self.manager.source_validator.get_source_for_task(task["id"])
        self.manager.update_source_authorization(
            src["id"],
            {"authorization_status": "rejected", "license_or_permission_note": "Revoked"},
        )
        with self.assertRaises(PublishValidationError):
            self.manager.publish_clip(clip_id, {})

        # Restore authorization -> publish succeeds
        self.manager.update_source_authorization(
            src["id"],
            {"authorization_status": "authorized", "license_or_permission_note": "Confirmed"},
        )
        uploaded = self.manager.publish_clip(clip_id, {})
        self.assertEqual(uploaded["upload_status"], "uploaded")
        self.assertEqual(uploaded["youtube_video_id"], "yt_unit_999")
        self.assertIn("yt_unit_999", uploaded["youtube_url"])

        # Gate 2: Duplicate upload blocked
        with self.assertRaises(PublishValidationError):
            self.manager.publish_clip(clip_id, {})

        # Overview published count == 1
        self.assertEqual(self.manager.get_overview()["counts"]["published"], 1)

        # Token redaction check across logs
        log_text = Path(self.settings["storage"]["log_file"]).read_text(encoding="utf-8")
        self.assertNotIn("SECRET_ACCESS_TOKEN_VALUE", log_text)
        self.assertNotIn("SECRET_REFRESH_TOKEN_VALUE", log_text)
        self.assertNotIn("SECRET_CLIENT_SECRET", log_text)

        # Disconnect removes token
        disc = self.manager.disconnect_youtube()
        self.assertFalse(disc["connected"])
        self.assertFalse(Path(self.settings["youtube"]["token_path"]).exists())


class TestPhase6HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _configure_yt_paths(_build_test_settings(self.tmp_dir), self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        secret_path = Path(self.settings["youtube"]["client_secret_path"])
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_text('{"installed":{"client_id":"x"}}', encoding="utf-8")

        self.video_path = _make_landscape_video(self.tmp_dir / "api_pub.mp4", duration_sec=4.0)
        self.fake_service = _FakeYouTubeService("yt_api_777")
        self.manager = AgencyManager(
            self.settings,
            transcribe_fn=_mock_whisper_4s,
            ai_transport_fn=_make_mock_ollama_transport(),
            youtube_service_factory=lambda _creds: self.fake_service,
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
            with opener.open(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_youtube_connect_approve_publish_api(self) -> None:
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][5]["status"], "implemented")

        status, yt_conn = self._request("POST", "/api/youtube/connect", {})
        self.assertEqual(status, 200)
        self.assertTrue(yt_conn["connected"])
        self.assertNotIn("SECRET_ACCESS_TOKEN_VALUE", json.dumps(yt_conn))

        status, task_res = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Publish API short",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 1,
                "validate_source": True,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner sample",
            },
        )
        self.assertEqual(status, 201)
        task_id = task_res["task"]["id"]

        self._request("POST", f"/api/tasks/{task_id}/analyze", {"sync": True})
        clip_id = self._request("POST", f"/api/tasks/{task_id}/clip", {"sync": True})[1]["clips"][0]["id"]
        self._request("POST", f"/api/clips/{clip_id}/metadata", {})

        # Unapproved publish -> 400
        status_unapproved, _ = self._request("POST", f"/api/clips/{clip_id}/publish", {})
        self.assertEqual(status_unapproved, 400)

        # Approve -> Publish -> 200
        status, app_res = self._request(
            "POST",
            f"/api/clips/{clip_id}/approve",
            {"privacy_status": "private", "scheduled_publish_at": "2026-12-20T12:00:00Z"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(app_res["upload"]["approval_status"], "approved")

        status, pub_res = self._request("POST", f"/api/clips/{clip_id}/publish", {})
        self.assertEqual(status, 200)
        self.assertEqual(pub_res["upload"]["youtube_video_id"], "yt_api_777")

        status, list_pub = self._request("GET", "/api/publishing")
        self.assertEqual(status, 200)
        self.assertEqual(len(list_pub["items"]), 1)
        self.assertEqual(list_pub["items"][0]["upload_status"], "uploaded")


if __name__ == "__main__":
    unittest.main()
