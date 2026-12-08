"""Automated unit and HTTP API integration tests for the One-Click Link-to-Short Autopilot."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from agents.clipper import build_srt_for_moment
from engine.manager import AgencyManager
from engine.pipeline import AutopilotValidationError
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings
from tests.test_phase4 import _make_landscape_video, _mock_whisper_4s
from tests.test_phase5 import _make_mock_ollama_transport


class TestAutopilotUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        self.sample_dl = _make_landscape_video(self.tmp_dir / "dl_auto.mp4", duration_sec=4.0)

        def _mock_download(_url: str, dest_dir: Path) -> Path:
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / "autopilot_mock.mp4"
            shutil.copy2(self.sample_dl, target)
            return target

        self.manager = AgencyManager(
            self.settings,
            transcribe_fn=_mock_whisper_4s,
            ai_transport_fn=_make_mock_ollama_transport(),
            download_fn=_mock_download,
        )

    def tearDown(self) -> None:
        self.manager.close()
        self._tmp.cleanup()

    def test_punchy_shorts_srt_chunking(self) -> None:
        segs = [
            {"start": 0.0, "end": 4.0, "text": "Why do vertical Shorts with punchy captions retain more viewers?"}
        ]
        srt = build_srt_for_moment(segs, 0.0, 4.0, wrap_width=24)
        self.assertIn("1\n00:00:00,000 -->", srt)
        self.assertIn("2\n", srt)
        for line in srt.splitlines():
            if "-->" not in line and not line.isdigit() and line.strip():
                self.assertLessEqual(len(line.strip()), 24)

    def test_autopilot_rejects_unverified_and_runs_full_url_chain(self) -> None:
        unauth = self.manager.create_task(
            {
                "instruction": "Autopilot unverified test",
                "source_type": "url",
                "source_input": "https://example.com/video",
                "niche": "Technology content",
                "requested_shorts": 1,
                "authorization_status": "unverified",
            }
        )
        with self.assertRaises(AutopilotValidationError):
            self.manager.start_task_autopilot(unauth["id"], sync=True)

        task = self.manager.create_task(
            {
                "instruction": "Create 1 tech Short from authorized URL",
                "source_type": "url",
                "source_input": "https://example.com/authorized-tech",
                "niche": "Technology content",
                "requested_shorts": 1,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner CC-BY video",
            }
        )
        res = self.manager.start_task_autopilot(task["id"], sync=True)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(res["clips"]), 1)
        clip = res["clips"][0]
        self.assertEqual(clip["width"], 1080)
        self.assertEqual(clip["height"], 1920)
        self.assertTrue(Path(clip["output_path"]).is_file())

        # Metadata <= 70 chars & clip landed in Publishing Center Approval Queue
        pub = self.manager.list_publishing()
        self.assertEqual(len(pub["items"]), 1)
        item = pub["items"][0]
        self.assertEqual(item["approval_status"], "pending_review")
        self.assertLessEqual(len(item["meta_title"]), 70)
        self.assertIn("#Shorts", item["meta_hashtags"])

        # Temp processing dir clean
        self.assertEqual(list(Path(self.settings["storage"]["media_processing"]).iterdir()), [])

    def test_authorized_url_task_auto_downloads_on_analyze(self) -> None:
        task = self.manager.create_task(
            {
                "instruction": "Analyze authorized URL directly",
                "source_type": "url",
                "source_input": "https://example.com/direct-analyze",
                "niche": "Technology content",
                "requested_shorts": 1,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner CC-BY",
            }
        )
        res = self.manager.start_task_analysis(task["id"], sync=True)
        self.assertEqual(res["analysis"]["status"], "completed")
        src = self.manager.source_validator.get_source_for_task(task["id"])
        self.assertEqual(src["source_type"], "local_file")
        self.assertTrue(Path(src["imported_path"]).is_file())

    def test_sync_agency_state_backfills_metadata_queue_and_cleans_temp(self) -> None:
        task = self.manager.create_task(
            {
                "instruction": "Sync test",
                "source_type": "local_file",
                "source_input": str(self.sample_dl),
                "niche": "Technology content",
                "requested_shorts": 1,
                "validate_source": True,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner test",
            }
        )
        self.manager.start_task_analysis(task["id"], sync=True)
        clip_id = self.manager.start_task_clipping(task["id"], sync=True)["clips"][0]["id"]

        # Drop a stale temp file in media/processing
        stale_file = Path(self.settings["storage"]["media_processing"]) / "stale.tmp"
        stale_file.write_text("stale", encoding="utf-8")

        res = self.manager.sync_agency_state()
        self.assertEqual(res["completed_clips_checked"], 1)
        self.assertEqual(res["metadata_backfilled"], 1)
        self.assertEqual(res["uploads_queued"], 1)
        self.assertEqual(res["temp_cleaned"], 1)
        self.assertGreaterEqual(res["recommendations_count"], 1)
        self.assertFalse(stale_file.exists())

        pub = self.manager.list_publishing()
        self.assertEqual(len(pub["items"]), 1)
        self.assertEqual(pub["items"][0]["approval_status"], "pending_review")


class TestAutopilotHTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        self.video_path = _make_landscape_video(self.tmp_dir / "api_auto.mp4", duration_sec=4.0)
        self.manager = AgencyManager(
            self.settings,
            transcribe_fn=_mock_whisper_4s,
            ai_transport_fn=_make_mock_ollama_transport(),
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

    def test_autopilot_async_endpoint_lands_in_approval_queue(self) -> None:
        status, task_res = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Autopilot local file",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 1,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner sample",
            },
        )
        self.assertEqual(status, 201)
        task_id = task_res["task"]["id"]

        status, ap_res = self._request("POST", f"/api/tasks/{task_id}/autopilot", {})
        self.assertEqual(status, 202)
        self.assertEqual(ap_res["mode"], "async")

        for _ in range(300):
            _, det = self._request("GET", f"/api/tasks/{task_id}")
            _, pub = self._request("GET", "/api/publishing")
            if det["task"]["status"] == "failed" or (
                det["task"]["status"] == "completed" and len(pub["items"]) >= 1
            ):
                break
            time.sleep(0.1)

        _, det = self._request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(det["task"]["status"], "completed")
        self.assertEqual(det["task"]["progress"], 100)

        _, pub = self._request("GET", "/api/publishing")
        self.assertEqual(len(pub["items"]), 1)
        self.assertEqual(pub["items"][0]["approval_status"], "pending_review")


if __name__ == "__main__":
    unittest.main()
