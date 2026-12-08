"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 5."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from engine.manager import AgencyManager
from integrations.ai import OllamaClient, OllamaResponseError, OllamaUnavailableError
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings
from tests.test_phase4 import _make_landscape_video, _mock_whisper_4s


def _make_mock_ollama_transport(calls_log: list[dict] | None = None, unreachable: bool = False, malformed: bool = False):
    def _transport(method: str, url: str, payload: dict | None, timeout: float):
        if calls_log is not None:
            calls_log.append({"method": method, "url": url, "payload": payload})
        if unreachable:
            raise URLError("Connection refused")
        if url.endswith("/api/tags"):
            return 200, {"models": [{"name": "qwen2.5-coder:3b"}]}
        if url.endswith("/api/generate"):
            if payload and payload.get("keep_alive") == 0:
                return 200, {"done": True}
            if malformed:
                return 200, {"response": "not-valid-json{"}
            prompt = (payload or {}).get("prompt", "")
            if "Candidate moments:" in prompt:
                # Extract moment IDs from prompt JSON
                marker = "Candidate moments:\n"
                after = prompt.split(marker, 1)[1].split("\n\nReturn JSON", 1)[0]
                moments = json.loads(after)
                rankings = [
                    {
                        "moment_id": m["moment_id"],
                        "ai_score": 91.5,
                        "rationale": "Strong opening question and clear vertical framing fit.",
                    }
                    for m in moments
                ]
                # Include one hallucinated ID to verify filtering
                rankings.append({"moment_id": 999999, "ai_score": 99.0, "rationale": "Ignore me"})
                return 200, {"response": json.dumps({"rankings": rankings})}
            return 200, {
                "response": json.dumps(
                    {
                        "title": "Why 1080x1920 Vertical Framing Matters for YouTube Shorts",
                        "description": "A concise explanation of why 1080x1920 vertical framing fills mobile screens cleanly.",
                        "hashtags": ["VerticalVideo", "YouTubeShorts", "TechTips"],
                        "keywords": ["youtube shorts", "1080x1920", "vertical video"],
                        "suggested_category": "Science & Technology",
                        "pinned_comment": "Do you prefer captions at the bottom or center?",
                    }
                )
            }
        return 404, {}

    return _transport


class TestPhase5OllamaUnit(unittest.TestCase):
    def test_ollama_client_status_json_and_errors(self) -> None:
        client = OllamaClient(transport_fn=_make_mock_ollama_transport())
        status = client.check_status()
        self.assertTrue(status["reachable"])
        self.assertTrue(status["model_available"])

        bad_client = OllamaClient(transport_fn=_make_mock_ollama_transport(unreachable=True))
        bad_status = bad_client.check_status()
        self.assertFalse(bad_status["reachable"])
        with self.assertRaises(OllamaUnavailableError):
            bad_client.generate_json(prompt="hi")

        malformed_client = OllamaClient(transport_fn=_make_mock_ollama_transport(malformed=True))
        with self.assertRaises(OllamaResponseError):
            malformed_client.generate_json(prompt="hi")

    def test_unload_called_before_whisper_and_ai_ranking_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            settings = _build_test_settings(tmp_dir)
            settings["processing"]["analysis_min_clip_seconds"] = 3
            video_path = _make_landscape_video(tmp_dir / "v.mp4", duration_sec=4.0)
            calls: list[dict] = []

            manager = AgencyManager(
                settings,
                transcribe_fn=_mock_whisper_4s,
                ai_transport_fn=_make_mock_ollama_transport(calls_log=calls),
            )
            try:
                task = manager.create_task(
                    {
                        "instruction": "Rank and generate metadata",
                        "source_type": "local_file",
                        "source_input": str(video_path),
                        "niche": "Technology content",
                        "requested_shorts": 1,
                        "validate_source": True,
                        "authorization_status": "authorized",
                        "license_or_permission_note": "Owner test",
                    }
                )
                manager.start_task_analysis(task["id"], sync=True)
                # Unload (keep_alive=0) should have been called before Whisper
                self.assertTrue(
                    any(
                        c["payload"] and c["payload"].get("keep_alive") == 0
                        for c in calls
                    )
                )

                rank_res = manager.ai_rank_task_moments(task["id"])
                self.assertEqual(len(rank_res["moments"]), 1)
                self.assertEqual(rank_res["moments"][0]["ai_score"], 91.5)

                clip_res = manager.start_task_clipping(task["id"], sync=True)
                clip_id = clip_res["clips"][0]["id"]

                meta = manager.generate_clip_metadata(clip_id)
                self.assertLessEqual(len(meta["title"]), 100)
                self.assertIn("#Shorts", meta["hashtags"])
                self.assertFalse(meta["owner_edited_flag"])

                edited = manager.update_clip_metadata(
                    clip_id,
                    {
                        "title": "Edited Short Title",
                        "description": "Edited description grounded in clip.",
                        "hashtags": ["#Shorts", "#Python"],
                        "keywords": ["python", "shorts"],
                        "suggested_category": "Education",
                        "pinned_comment": "Edited pinned comment",
                    },
                )
                self.assertTrue(edited["owner_edited_flag"])
                self.assertEqual(edited["title"], "Edited Short Title")
            finally:
                manager.close()


class TestPhase5HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        self.video_path = _make_landscape_video(self.tmp_dir / "api_v.mp4", duration_sec=4.0)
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

    def test_ai_status_rank_metadata_and_conflict_lock(self) -> None:
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][4]["status"], "implemented")

        status, ai_status = self._request("GET", "/api/ai/status")
        self.assertEqual(status, 200)
        self.assertTrue(ai_status["reachable"])

        status, task_res = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Create tech short",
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

        # Hold processing lock to verify 409 Conflict
        self.manager._processing_lock.acquire()
        try:
            status_c, _ = self._request("POST", f"/api/tasks/{task_id}/ai-rank", {})
            self.assertEqual(status_c, 409)
        finally:
            self.manager._processing_lock.release()

        status, rank_res = self._request("POST", f"/api/tasks/{task_id}/ai-rank", {})
        self.assertEqual(status, 200)
        self.assertEqual(rank_res["moments"][0]["ai_score"], 91.5)

        status, clip_res = self._request("POST", f"/api/tasks/{task_id}/clip", {"sync": True})
        self.assertEqual(status, 200)
        clip_id = clip_res["clips"][0]["id"]

        status, meta_res = self._request("POST", f"/api/clips/{clip_id}/metadata", {})
        self.assertEqual(status, 200)
        self.assertEqual(meta_res["metadata"]["suggested_category"], "Science & Technology")

        status, get_meta = self._request("GET", f"/api/clips/{clip_id}/metadata")
        self.assertEqual(status, 200)
        self.assertIsNotNone(get_meta["metadata"])

        status, put_meta = self._request(
            "PUT",
            f"/api/clips/{clip_id}/metadata",
            {
                "title": "Updated Short Title",
                "description": "Updated description.",
                "hashtags": ["#Shorts", "#Tech"],
                "keywords": ["tech"],
                "suggested_category": "Science & Technology",
                "pinned_comment": "Thoughts?",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(put_meta["metadata"]["owner_edited_flag"])


if __name__ == "__main__":
    unittest.main()
