"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 4."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from agents.clipper import (
    ClipNotFoundError,
    ClipValidationError,
    build_srt_for_moment,
    format_srt_timestamp,
)
from engine.manager import AgencyManager
from engine.media_input import inspect_video_ffprobe
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings


def _make_landscape_video(dest: Path, duration_sec: float = 4.0) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=1280x720:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=520",
            "-t",
            str(duration_sec),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            str(dest),
        ],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    return dest


def _mock_whisper_4s(_wav: Path, _model: str) -> dict:
    segs = [
        {"start": 0.0, "end": 2.0, "text": "Why does vertical framing matter for Shorts?"},
        {"start": 2.0, "end": 4.0, "text": "Because 1080 by 1920 fills mobile screens cleanly."},
    ]
    return {"language": "en", "text": " ".join(s["text"] for s in segs), "segments": segs}


class TestPhase4ClipperUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        self.video_path = _make_landscape_video(self.tmp_dir / "landscape.mp4", duration_sec=4.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_srt_timestamp_and_relative_shifting(self) -> None:
        self.assertEqual(format_srt_timestamp(0.0), "00:00:00,000")
        self.assertEqual(format_srt_timestamp(65.432), "00:01:05,432")

        segments = [
            {"start": 5.0, "end": 12.0, "text": "Earlier segment ignored."},
            {"start": 12.0, "end": 18.5, "text": "Overlapping start clipped cleanly."},
            {"start": 19.0, "end": 32.0, "text": "Second cue clamped to end."},
        ]
        srt = build_srt_for_moment(segments, clip_start=15.0, clip_end=30.0)
        self.assertIn("1\n00:00:00,000 -->", srt)
        self.assertIn("--> 00:00:03,500\nclipped cleanly.", srt)
        self.assertIn("00:00:04,000 -->", srt)
        self.assertIn("--> 00:00:15,000\nend.", srt)
        self.assertNotIn("Earlier segment", srt)

    def test_clipping_preconditions_and_real_vertical_render(self) -> None:
        manager = AgencyManager(self.settings, transcribe_fn=_mock_whisper_4s)
        try:
            task = manager.create_task(
                {
                    "instruction": "Render vertical short with burned captions",
                    "source_type": "local_file",
                    "source_input": str(self.video_path),
                    "niche": "Technology content",
                    "requested_shorts": 1,
                    "validate_source": True,
                    "authorization_status": "authorized",
                    "license_or_permission_note": "Owner test clip",
                }
            )

            # Cannot clip before Phase 3 analysis
            with self.assertRaises(ClipValidationError):
                manager.start_task_clipping(task["id"], sync=True)

            # Run Phase 3 analysis
            analysis = manager.start_task_analysis(task["id"], sync=True)
            moment_id = analysis["moments"][0]["id"]

            # Unknown moment rejected
            with self.assertRaises(ClipNotFoundError):
                manager.start_task_clipping(task["id"], moment_id=999999, sync=True)

            # Unselect all -> rejected
            manager.set_moment_selected(moment_id, {"selected": False})
            with self.assertRaises(ClipValidationError):
                manager.start_task_clipping(task["id"], sync=True)

            # Re-select and render real 1080x1920 Short with burned SRT captions
            manager.set_moment_selected(moment_id, {"selected": True})
            clip_res = manager.start_task_clipping(
                task["id"], captions_enabled=True, sync=True
            )
            self.assertEqual(len(clip_res["clips"]), 1)
            clip = clip_res["clips"][0]
            self.assertEqual(clip["status"], "completed")
            self.assertEqual(clip["width"], 1080)
            self.assertEqual(clip["height"], 1920)
            self.assertTrue(clip["captions_enabled"])
            self.assertGreater(clip["file_size_bytes"], 0)

            out_file = Path(clip["output_path"])
            srt_file = Path(clip["srt_path"])
            thumb_file = Path(clip["thumbnail_path"])
            self.assertTrue(out_file.is_file())
            self.assertTrue(srt_file.is_file())
            self.assertTrue(thumb_file.is_file())

            # Independent FFprobe check on output
            probed = inspect_video_ffprobe(out_file)
            self.assertEqual(probed["width"], 1080)
            self.assertEqual(probed["height"], 1920)
            self.assertTrue(probed["has_audio"])
            self.assertGreater(probed["duration_seconds"], 3.0)

            # Temp processing directory must be clean
            processing_dir = Path(self.settings["storage"]["media_processing"])
            self.assertEqual(list(processing_dir.iterdir()), [])
        finally:
            manager.close()

    def test_recover_stale_rendering_clips_on_restart(self) -> None:
        manager = AgencyManager(self.settings, transcribe_fn=_mock_whisper_4s)
        try:
            task = manager.create_task(
                {
                    "instruction": "Stale clip recovery",
                    "source_type": "local_file",
                    "source_input": str(self.video_path),
                    "niche": "Technology content",
                    "requested_shorts": 1,
                    "validate_source": True,
                    "authorization_status": "authorized",
                    "license_or_permission_note": "Owner test clip",
                }
            )
            analysis = manager.start_task_analysis(task["id"], sync=True)
            m_id = analysis["moments"][0]["id"]
            with manager.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO exported_clips (
                        task_id, candidate_moment_id, output_path, captions_enabled, status, created_at
                    )
                    VALUES (?, ?, 'dummy.mp4', 1, 'rendering', '2026-12-05T00:00:00Z');
                    """,
                    (task["id"], m_id),
                )
        finally:
            manager.close()

        restarted = AgencyManager(self.settings, transcribe_fn=_mock_whisper_4s)
        try:
            clips = restarted.list_task_clips(task["id"])["clips"]
            self.assertEqual(len(clips), 1)
            self.assertEqual(clips[0]["status"], "failed")
        finally:
            restarted.close()


class TestPhase4HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        self.video_path = _make_landscape_video(self.tmp_dir / "api_clip.mp4", duration_sec=4.0)
        self.manager = AgencyManager(self.settings, transcribe_fn=_mock_whisper_4s)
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

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | bytes]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return resp.status, json.loads(raw.decode("utf-8"))
                return resp.status, raw
        except HTTPError as err:
            raw = err.read()
            ctype = err.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return err.code, json.loads(raw.decode("utf-8"))
            return err.code, raw

    def test_clip_api_async_exports_and_media_preview(self) -> None:
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][3]["status"], "implemented")

        status, task_res = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Clip vertical short",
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

        status, _ = self._request("POST", f"/api/tasks/{task_id}/analyze", {"sync": True})
        self.assertEqual(status, 200)

        # Async clip trigger -> 202 Accepted
        status, clip_start = self._request(
            "POST",
            f"/api/tasks/{task_id}/clip",
            {"captions_enabled": True},
        )
        self.assertEqual(status, 202)
        self.assertEqual(clip_start["status"], "rendering")

        clips_res = None
        for _ in range(120):
            status, res = self._request("GET", f"/api/tasks/{task_id}/clips")
            self.assertEqual(status, 200)
            if res["clips"] and res["clips"][0]["status"] == "completed":
                clips_res = res
                break
            time.sleep(0.1)

        self.assertIsNotNone(clips_res)
        clip = clips_res["clips"][0]
        self.assertEqual(clip["width"], 1080)
        self.assertEqual(clip["height"], 1920)

        status, exports_res = self._request("GET", "/api/exports")
        self.assertEqual(status, 200)
        self.assertEqual(len(exports_res["clips"]), 1)

        # Media preview routes serve generated files and block traversal
        status_mp4, mp4_bytes = self._request("GET", f"/media/exports/{clip['output_filename']}")
        self.assertEqual(status_mp4, 200)
        self.assertGreater(len(mp4_bytes), 1000)

        status_jpg, jpg_bytes = self._request("GET", f"/media/thumbnails/{clip['thumbnail_filename']}")
        self.assertEqual(status_jpg, 200)
        self.assertGreater(len(jpg_bytes), 500)

        status_trav, _ = self._request("GET", "/media/exports/../../0607.mp4")
        self.assertIn(status_trav, (403, 404))


if __name__ == "__main__":
    unittest.main()
