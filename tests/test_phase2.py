"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 2."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from engine.manager import AgencyManager, load_settings
from engine.media_input import SourceValidationError, parse_fps, safe_copy_to_incoming
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings

SAMPLE_VIDEO = Path(r"T:\YouTubeAgency\0607.mp4")


class _StubTargetHandler(BaseHTTPRequestHandler):
    """Local HTTP target server for deterministic URL reachability tests."""

    def log_message(self, format: str, *args) -> None:
        return

    def do_HEAD(self) -> None:
        if self.path == "/ok-video":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "2048")
            self.end_headers()
        elif self.path == "/head-not-allowed":
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.end_headers()
        elif self.path == "/restricted":
            self.send_response(HTTPStatus.FORBIDDEN)
            self.end_headers()
        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/head-not-allowed":
            body = b"\x00"
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/restricted":
            self.send_response(HTTPStatus.FORBIDDEN)
            self.end_headers()
        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()


class TestPhase2MediaInput(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.manager = AgencyManager(self.settings)

    def tearDown(self) -> None:
        self.manager.close()
        self._tmp.cleanup()

    def test_parse_fps_handles_fractions_and_invalid_values(self) -> None:
        self.assertEqual(parse_fps("30/1"), 30.0)
        self.assertEqual(parse_fps("30000/1001"), 29.97)
        self.assertIsNone(parse_fps("0/0"))
        self.assertIsNone(parse_fps(None))
        self.assertIsNone(parse_fps("not-a-rate"))

    def test_ffprobe_inspection_on_sample_video_leaves_source_untouched(self) -> None:
        self.assertTrue(SAMPLE_VIDEO.is_file(), "Sample video 0607.mp4 must exist.")
        before_stat = SAMPLE_VIDEO.stat()

        record = self.manager.validate_source(
            {
                "source_type": "local_file",
                "source_value": str(SAMPLE_VIDEO),
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner local sample video",
                "copy_to_incoming": False,
            }
        )

        after_stat = SAMPLE_VIDEO.stat()
        self.assertEqual(before_stat.st_size, after_stat.st_size)
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)

        self.assertEqual(record["validation_status"], "valid")
        self.assertEqual(record["authorization_status"], "authorized")
        self.assertIsNotNone(record["verified_at"])
        self.assertIsNone(record["imported_path"])

        meta = record["media_metadata"]
        self.assertIsNotNone(meta)
        self.assertEqual(meta["width"], 1920)
        self.assertEqual(meta["height"], 1080)
        self.assertEqual(meta["fps"], 30.0)
        self.assertEqual(meta["video_codec"], "h264")
        self.assertTrue(meta["has_audio"])
        self.assertEqual(meta["audio_codec"], "aac")
        self.assertGreater(meta["duration_seconds"], 90.0)
        self.assertEqual(meta["file_size_bytes"], before_stat.st_size)

    def test_invalid_local_files_are_recorded_safely(self) -> None:
        missing = self.manager.validate_source(
            {
                "source_type": "local_file",
                "source_value": str(self.tmp_dir / "does_not_exist.mp4"),
            }
        )
        self.assertEqual(missing["validation_status"], "invalid")
        self.assertIn("not found", missing["validation_error"].lower())

        bad_ext_path = self.tmp_dir / "notes.txt"
        bad_ext_path.write_text("hello", encoding="utf-8")
        bad_ext = self.manager.validate_source(
            {
                "source_type": "local_file",
                "source_value": str(bad_ext_path),
            }
        )
        self.assertEqual(bad_ext["validation_status"], "invalid")
        self.assertIn("Unsupported video extension", bad_ext["validation_error"])

        corrupt_mp4 = self.tmp_dir / "corrupt.mp4"
        corrupt_mp4.write_bytes(b"not a real mp4 stream")
        corrupt = self.manager.validate_source(
            {
                "source_type": "local_file",
                "source_value": str(corrupt_mp4),
            }
        )
        self.assertEqual(corrupt["validation_status"], "invalid")
        self.assertIsNotNone(corrupt["validation_error"])

    def test_safe_copy_to_incoming_and_disk_space_guard(self) -> None:
        tiny_video = self.tmp_dir / "tiny_source.mp4"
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
                "0.5",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(tiny_video),
            ],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
        )
        orig_bytes = tiny_video.read_bytes()

        record = self.manager.validate_source(
            {
                "source_type": "local_file",
                "source_value": str(tiny_video),
                "authorization_status": "authorized",
                "license_or_permission_note": "Generated test clip",
                "copy_to_incoming": True,
            }
        )
        self.assertEqual(record["validation_status"], "valid")
        self.assertIsNotNone(record["imported_path"])
        copied_path = Path(record["imported_path"])
        self.assertTrue(copied_path.is_file())
        self.assertEqual(copied_path.parent, Path(self.settings["storage"]["media_incoming"]))
        self.assertEqual(tiny_video.read_bytes(), orig_bytes)

        incoming_files = self.manager.list_sources()["incoming_files"]
        self.assertEqual(len(incoming_files), 1)

        with self.assertRaises(ValueError):
            safe_copy_to_incoming(
                tiny_video,
                Path(self.settings["storage"]["media_incoming"]),
                min_free_disk_gb=999999.0,
            )

    def test_url_reachability_and_authorization_rules(self) -> None:
        with self.assertRaises(SourceValidationError):
            self.manager.validate_source(
                {
                    "source_type": "url",
                    "source_value": "https://example.com/clip.mp4",
                    "authorization_status": "authorized",
                    "license_or_permission_note": "",
                }
            )

        with self.assertRaises(SourceValidationError):
            self.manager.validate_source(
                {
                    "source_type": "url",
                    "source_value": "ftp://example.com/clip.mp4",
                }
            )

        stub = ThreadingHTTPServer(("127.0.0.1", 0), _StubTargetHandler)
        port = stub.server_address[1]
        thread = threading.Thread(target=stub.serve_forever, daemon=True)
        thread.start()
        try:
            ok_rec = self.manager.validate_source(
                {
                    "source_type": "url",
                    "source_value": f"http://127.0.0.1:{port}/ok-video",
                }
            )
            self.assertEqual(ok_rec["validation_status"], "valid")
            self.assertEqual(ok_rec["authorization_status"], "unverified")
            self.assertTrue(ok_rec["media_metadata"]["reachable"])
            self.assertTrue(ok_rec["media_metadata"]["is_direct_media"])

            fallback_rec = self.manager.validate_source(
                {
                    "source_type": "url",
                    "source_value": f"http://127.0.0.1:{port}/head-not-allowed",
                }
            )
            self.assertEqual(fallback_rec["validation_status"], "valid")
            self.assertFalse(fallback_rec["media_metadata"]["is_direct_media"])

            forbidden_rec = self.manager.validate_source(
                {
                    "source_type": "url",
                    "source_value": f"http://127.0.0.1:{port}/restricted",
                }
            )
            self.assertEqual(forbidden_rec["validation_status"], "rejected")
            self.assertIn("403", forbidden_rec["validation_error"])

            missing_rec = self.manager.validate_source(
                {
                    "source_type": "url",
                    "source_value": f"http://127.0.0.1:{port}/missing",
                }
            )
            self.assertEqual(missing_rec["validation_status"], "unreachable")
        finally:
            stub.shutdown()
            stub.server_close()
            thread.join(timeout=5)


class TestPhase2HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.manager = AgencyManager(self.settings)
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
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_phase2_api_sources_and_task_validation(self) -> None:
        # Phase 2 marked implemented in settings
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][1]["status"], "implemented")

        # Standalone source validation against 0607.mp4
        status, val_res = self._request(
            "POST",
            "/api/sources/validate",
            {
                "source_type": "local_file",
                "source_value": str(SAMPLE_VIDEO),
                "authorization_status": "unverified",
            },
        )
        self.assertEqual(status, 201)
        source_id = val_res["source"]["id"]
        self.assertEqual(val_res["source"]["validation_status"], "valid")
        self.assertEqual(val_res["source"]["media_metadata"]["width"], 1920)

        # Update authorization requires note when authorizing
        status, bad_auth = self._request(
            "POST",
            f"/api/sources/{source_id}/authorization",
            {"authorization_status": "authorized", "license_or_permission_note": ""},
        )
        self.assertEqual(status, 400)

        status, good_auth = self._request(
            "POST",
            f"/api/sources/{source_id}/authorization",
            {
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner video confirmed",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(good_auth["source"]["authorization_status"], "authorized")

        # List and detail endpoints
        status, list_res = self._request("GET", "/api/sources?validation_status=valid")
        self.assertEqual(status, 200)
        self.assertEqual(len(list_res["sources"]), 1)

        status, detail_res = self._request("GET", f"/api/sources/{source_id}")
        self.assertEqual(status, 200)
        self.assertEqual(detail_res["source"]["id"], source_id)

        # Create task without immediate validation, then validate via task endpoint
        status, task_res = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Inspect 0607.mp4 and queue 3 shorts",
                "source_type": "local_file",
                "source_input": str(SAMPLE_VIDEO),
                "niche": "Gaming highlights",
                "requested_shorts": 3,
                "validate_source": False,
            },
        )
        self.assertEqual(status, 201)
        task_id = task_res["task"]["id"]

        status, task_val_res = self._request(
            "POST",
            f"/api/tasks/{task_id}/validate-source",
            {},
        )
        self.assertEqual(status, 200)
        self.assertEqual(task_val_res["source"]["validation_status"], "valid")
        self.assertEqual(task_val_res["source"]["media_metadata"]["height"], 1080)

        status, full_task = self._request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertIsNotNone(full_task["source"])
        self.assertEqual(full_task["source"]["task_id"], task_id)


if __name__ == "__main__":
    unittest.main()
