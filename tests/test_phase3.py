"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 3."""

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

from agents.analyzer import (
    AnalysisConflictError,
    AnalysisValidationError,
    extract_audio_wav,
    select_candidate_moments,
)
from engine.manager import AgencyManager
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings


def _make_sample_video(dest: Path, duration_sec: float = 2.0) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            str(duration_sec),
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(dest),
        ],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=20,
    )
    return dest


def _mock_whisper_success(_wav_path: Path, _model_name: str) -> dict:
    segments = [
        {"start": 0.0, "end": 6.5, "text": "Why do most Python tools run slowly on laptops?"},
        {"start": 6.6, "end": 14.0, "text": "Here is the secret about CPU memory limits and local AI models."},
        {"start": 14.1, "end": 22.0, "text": "When you stream audio in 16 kilohertz mono, RAM stays tiny."},
        {"start": 22.2, "end": 30.0, "text": "That lets your system transcribe reliably without crashing."},
        {"start": 31.0, "end": 40.0, "text": "Second tip: always clean up temporary files right after processing."},
        {"start": 40.2, "end": 49.5, "text": "Never leave gigabytes of WAV files sitting inside temp folders."},
        {"start": 50.0, "end": 62.0, "text": "This software architecture keeps local automation fast and free."},
    ]
    return {
        "language": "en",
        "text": " ".join(s["text"] for s in segments),
        "segments": segments,
    }


class TestPhase3AnalyzerUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.video_path = _make_sample_video(self.tmp_dir / "sample.mp4", duration_sec=1.5)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ffmpeg_extracts_16khz_mono_wav(self) -> None:
        wav_path = self.tmp_dir / "out.wav"
        extract_audio_wav(self.video_path, wav_path)
        self.assertTrue(wav_path.is_file())

        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                str(wav_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        streams = json.loads(probe.stdout)["streams"]
        self.assertEqual(len(streams), 1)
        self.assertEqual(int(streams[0]["channels"]), 1)
        self.assertEqual(int(streams[0]["sample_rate"]), 16000)

    def test_select_candidate_moments_respects_boundaries_and_ranking(self) -> None:
        segments = _mock_whisper_success(self.tmp_dir / "unused.wav", "base")["segments"]
        moments = select_candidate_moments(
            segments,
            niche="Technology content",
            instruction="Find the best python and local AI tips",
            requested_shorts=2,
            min_clip_seconds=15.0,
            max_clip_seconds=58.0,
            target_clip_seconds=35.0,
        )
        self.assertGreaterEqual(len(moments), 2)
        valid_starts = {s["start"] for s in segments}
        valid_ends = {s["end"] for s in segments}
        for m in moments:
            self.assertIn(m["start_seconds"], valid_starts)
            self.assertIn(m["end_seconds"], valid_ends)
            self.assertGreaterEqual(m["duration_seconds"], 15.0)
            self.assertLessEqual(m["duration_seconds"], 58.0)

        selected_count = sum(1 for m in moments if m["selected_flag"] == 1)
        self.assertEqual(selected_count, 2)
        self.assertGreaterEqual(moments[0]["score"], moments[1]["score"])

    def test_preconditions_and_temp_wav_cleanup_on_success_and_failure(self) -> None:
        manager = AgencyManager(self.settings, transcribe_fn=_mock_whisper_success)
        try:
            # Unvalidated/unverified task rejected
            task_unauth = manager.create_task(
                {
                    "instruction": "Analyze sample video",
                    "source_type": "local_file",
                    "source_input": str(self.video_path),
                    "niche": "Technology content",
                    "requested_shorts": 2,
                    "validate_source": True,
                    "authorization_status": "unverified",
                }
            )
            with self.assertRaises(AnalysisValidationError):
                manager.start_task_analysis(task_unauth["id"], sync=True)

            # Unsupported model rejected
            task_ok = manager.create_task(
                {
                    "instruction": "Analyze authorized python video",
                    "source_type": "local_file",
                    "source_input": str(self.video_path),
                    "niche": "Technology content",
                    "requested_shorts": 2,
                    "validate_source": True,
                    "authorization_status": "authorized",
                    "license_or_permission_note": "Owner test video",
                }
            )
            with self.assertRaises(AnalysisValidationError):
                manager.start_task_analysis(task_ok["id"], model_name="large", sync=True)

            # Successful analysis cleans up temp WAV
            res = manager.start_task_analysis(task_ok["id"], model_name="base", sync=True)
            self.assertEqual(res["analysis"]["status"], "completed")
            self.assertEqual(res["analysis"]["language"], "en")
            self.assertGreaterEqual(len(res["moments"]), 2)

            processing_dir = Path(self.settings["storage"]["media_processing"])
            leftover_wavs = list(processing_dir.glob("*.wav"))
            self.assertEqual(leftover_wavs, [])
        finally:
            manager.close()

        # Failure inside Whisper also cleans up temp WAV and marks task failed
        def _failing_whisper(_wav: Path, _model: str) -> dict:
            raise RuntimeError("Simulated Whisper failure")

        fail_manager = AgencyManager(self.settings, transcribe_fn=_failing_whisper)
        try:
            task_fail = fail_manager.create_task(
                {
                    "instruction": "Trigger whisper failure cleanup test",
                    "source_type": "local_file",
                    "source_input": str(self.video_path),
                    "niche": "Technology content",
                    "requested_shorts": 1,
                    "validate_source": True,
                    "authorization_status": "authorized",
                    "license_or_permission_note": "Owner test video",
                }
            )
            with self.assertRaises(RuntimeError):
                fail_manager.start_task_analysis(task_fail["id"], sync=True)

            after = fail_manager.get_task_analysis(task_fail["id"])
            self.assertEqual(after["task"]["status"], "failed")
            self.assertEqual(after["analysis"]["status"], "failed")
            processing_dir = Path(self.settings["storage"]["media_processing"])
            self.assertEqual(list(processing_dir.glob("*.wav")), [])
        finally:
            fail_manager.close()

    def test_recover_stale_runs_on_restart(self) -> None:
        manager = AgencyManager(self.settings, transcribe_fn=_mock_whisper_success)
        try:
            t = manager.create_task(
                {
                    "instruction": "Stale recovery test",
                    "source_type": "local_file",
                    "source_input": str(self.video_path),
                    "niche": "Technology content",
                    "requested_shorts": 1,
                }
            )
            with manager.db.connect() as conn:
                conn.execute("UPDATE tasks SET status = 'processing' WHERE id = ?;", (t["id"],))
                conn.execute(
                    """
                    INSERT INTO analysis_runs (task_id, model_name, status, full_text, created_at)
                    VALUES (?, 'base', 'running', '', '2026-12-05T00:00:00Z');
                    """,
                    (t["id"],),
                )
        finally:
            manager.close()

        restarted = AgencyManager(self.settings, transcribe_fn=_mock_whisper_success)
        try:
            recovered = restarted.get_task_analysis(t["id"])
            self.assertEqual(recovered["task"]["status"], "failed")
            self.assertEqual(recovered["analysis"]["status"], "failed")
        finally:
            restarted.close()


class TestPhase3HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.video_path = _make_sample_video(self.tmp_dir / "api_sample.mp4", duration_sec=1.5)

        self._gate = threading.Event()
        self._started = threading.Event()

        def _controlled_whisper(wav: Path, model: str) -> dict:
            self._started.set()
            self._gate.wait(timeout=5)
            return _mock_whisper_success(wav, model)

        self.manager = AgencyManager(self.settings, transcribe_fn=_controlled_whisper)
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
        self._gate.set()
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
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_async_analysis_conflict_lock_and_moment_selection(self) -> None:
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][2]["status"], "implemented")

        status, t1 = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Analyze Python local AI tips",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 2,
                "validate_source": True,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner test sample",
            },
        )
        self.assertEqual(status, 201)
        t1_id = t1["task"]["id"]

        status, t2 = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Second task",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 1,
                "validate_source": True,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner test sample",
            },
        )
        self.assertEqual(status, 201)
        t2_id = t2["task"]["id"]

        # Start async analysis on task 1 -> 202 Accepted
        status, start_res = self._request("POST", f"/api/tasks/{t1_id}/analyze", {"model_name": "base"})
        self.assertEqual(status, 202)
        self.assertEqual(start_res["status"], "running")

        self.assertTrue(self._started.wait(timeout=5))

        # Second concurrent job rejected with 409 Conflict
        status, conflict_res = self._request("POST", f"/api/tasks/{t2_id}/analyze", {"model_name": "base"})
        self.assertEqual(status, 409)
        self.assertIn("error", conflict_res)

        # Let first job finish
        self._gate.set()
        final_data = None
        for _ in range(50):
            status, res = self._request("GET", f"/api/tasks/{t1_id}/analysis")
            self.assertEqual(status, 200)
            if (
                res["task"]["status"] == "completed"
                and res["analysis"]
                and res["analysis"]["status"] == "completed"
            ):
                final_data = res
                break
            time.sleep(0.05)

        self.assertIsNotNone(final_data)
        self.assertEqual(final_data["task"]["status"], "completed")
        self.assertEqual(final_data["task"]["progress"], 100)
        self.assertEqual(len(final_data["analysis"]["segments"]), 7)
        self.assertGreaterEqual(len(final_data["moments"]), 2)

        # Toggle moment selection
        moment_id = final_data["moments"][0]["id"]
        status, toggle_res = self._request(
            "POST", f"/api/moments/{moment_id}/select", {"selected": False}
        )
        self.assertEqual(status, 200)
        self.assertFalse(toggle_res["moment"]["selected_flag"])


if __name__ == "__main__":
    unittest.main()
