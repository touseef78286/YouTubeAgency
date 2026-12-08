"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 1."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from engine.manager import AgencyManager, load_settings
from engine.task_queue import (
    TaskNotFoundError,
    TaskTransitionError,
    TaskValidationError,
)
from main import DASHBOARD_DIR, create_server


def _build_test_settings(tmp_dir: Path) -> dict:
    settings = copy.deepcopy(load_settings())
    settings["storage"]["workspace_root"] = str(tmp_dir)
    settings["storage"]["database_path"] = str(tmp_dir / "database" / "agency.db")
    settings["storage"]["log_file"] = str(tmp_dir / "logs" / "agency.log")
    settings["storage"]["media_incoming"] = str(tmp_dir / "media" / "incoming")
    settings["storage"]["media_processing"] = str(tmp_dir / "media" / "processing")
    settings["storage"]["media_exports"] = str(tmp_dir / "media" / "exports")
    settings["storage"]["media_thumbnails"] = str(tmp_dir / "media" / "thumbnails")
    settings["storage"]["min_free_disk_gb"] = 0.05
    return settings


class TestEngineAndPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.manager = AgencyManager(self.settings)

    def tearDown(self) -> None:
        self.manager.close()
        self._tmp.cleanup()

    def test_settings_and_database_initialization(self) -> None:
        base_settings = load_settings()
        self.assertEqual(base_settings["server"]["host"], "127.0.0.1")
        self.assertIn("Gaming highlights", base_settings["niches"])
        self.assertTrue(Path(self.settings["storage"]["database_path"]).is_file())
        self.assertTrue(self.manager.db.health_check())

    def test_validation_rejects_invalid_inputs(self) -> None:
        invalid_cases = [
            {
                "instruction": "   ",
                "source_type": "local_file",
                "source_input": "video.mp4",
                "niche": "Gaming highlights",
                "requested_shorts": 3,
            },
            {
                "instruction": "Make shorts",
                "source_type": "invalid_type",
                "source_input": "video.mp4",
                "niche": "Gaming highlights",
                "requested_shorts": 3,
            },
            {
                "instruction": "Make shorts",
                "source_type": "local_file",
                "source_input": "",
                "niche": "Gaming highlights",
                "requested_shorts": 3,
            },
            {
                "instruction": "Make shorts",
                "source_type": "url",
                "source_input": "ftp://example.com/video.mp4",
                "niche": "Gaming highlights",
                "requested_shorts": 3,
            },
            {
                "instruction": "Make shorts",
                "source_type": "url",
                "source_input": "https://example.com/video",
                "niche": "Unknown Niche",
                "requested_shorts": 3,
            },
            {
                "instruction": "Make shorts",
                "source_type": "url",
                "source_input": "https://example.com/video",
                "niche": "Gaming highlights",
                "requested_shorts": 0,
            },
            {
                "instruction": "Make shorts",
                "source_type": "url",
                "source_input": "https://example.com/video",
                "niche": "Gaming highlights",
                "requested_shorts": 11,
            },
            {
                "instruction": "Make shorts",
                "source_type": "url",
                "source_input": "https://example.com/video",
                "niche": "Gaming highlights",
                "requested_shorts": True,
            },
        ]

        for payload in invalid_cases:
            with self.assertRaises(TaskValidationError):
                self.manager.create_task(payload)

        warnings = self.manager.list_logs(level="WARNING")
        self.assertEqual(len(warnings), len(invalid_cases))

    def test_task_lifecycle_and_persistence_across_restart(self) -> None:
        created = self.manager.create_task(
            {
                "instruction": "Create three engaging gaming shorts from this clip.",
                "source_type": "local_file",
                "source_input": r"T:\YouTubeAgency\0607.mp4",
                "niche": "Gaming highlights",
                "requested_shorts": 3,
            }
        )
        task_id = created["id"]
        self.assertEqual(created["status"], "queued")
        self.assertEqual(created["progress"], 0)
        self.assertTrue(created["title"])

        paused = self.manager.perform_task_action(task_id, "pause")
        self.assertEqual(paused["status"], "paused")

        with self.assertRaises(TaskTransitionError):
            self.manager.perform_task_action(task_id, "pause")

        resumed = self.manager.perform_task_action(task_id, "resume")
        self.assertEqual(resumed["status"], "queued")

        with self.assertRaises(TaskTransitionError):
            self.manager.perform_task_action(task_id, "resume")

        cancelled = self.manager.perform_task_action(task_id, "cancel")
        self.assertEqual(cancelled["status"], "cancelled")

        with self.assertRaises(TaskTransitionError):
            self.manager.perform_task_action(task_id, "cancel")

        retried = self.manager.perform_task_action(task_id, "retry")
        self.assertEqual(retried["status"], "queued")

        with self.assertRaises(TaskTransitionError):
            self.manager.perform_task_action(task_id, "retry")

        with self.assertRaises(TaskNotFoundError):
            self.manager.perform_task_action(99999, "cancel")

        # Simulate backend restart pointing to the same SQLite database
        self.manager.close()
        restarted_manager = AgencyManager(self.settings)
        try:
            details = restarted_manager.get_task_with_logs(task_id)
            self.assertEqual(details["task"]["id"], task_id)
            self.assertEqual(details["task"]["status"], "queued")
            self.assertGreaterEqual(len(details["logs"]), 5)
            overview = restarted_manager.get_overview()
            self.assertEqual(overview["counts"]["total"], 1)
            self.assertEqual(overview["counts"]["queued"], 1)
            self.assertEqual(overview["counts"]["published"], 0)
            self.assertTrue(Path(self.settings["storage"]["log_file"]).is_file())
        finally:
            restarted_manager.close()
            # Recreate self.manager for tearDown
            self.manager = AgencyManager(self.settings)

    def test_retry_failed_task_clears_error_and_progress(self) -> None:
        task = self.manager.create_task(
            {
                "instruction": "Find podcast clips",
                "source_type": "discovery",
                "niche": "Podcasts",
                "requested_shorts": 2,
            }
        )
        with self.manager.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'failed', progress = 40, error_message = 'Simulated failure' WHERE id = ?;",
                (task["id"],),
            )

        retried = self.manager.perform_task_action(task["id"], "retry")
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["progress"], 0)
        self.assertIsNone(retried["error_message"])


class TestHTTPAPI(unittest.TestCase):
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

    def _request(self, method: str, path: str, body: dict | str | None = None) -> tuple[int, dict | str]:
        data = None
        headers = {}
        if isinstance(body, dict):
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif isinstance(body, str):
            data = body.encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                parsed = json.loads(raw) if "application/json" in ctype else raw
                return resp.status, parsed
        except HTTPError as err:
            raw = err.read().decode("utf-8")
            ctype = err.headers.get("Content-Type", "")
            parsed = json.loads(raw) if "application/json" in ctype and raw else raw
            return err.code, parsed

    def test_host_restriction_enforced(self) -> None:
        with self.assertRaises(ValueError):
            create_server(self.manager, host="0.0.0.0", port=0)

    def test_static_dashboard_and_traversal_protection(self) -> None:
        status, html = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("YouTubeAgency", html)

        status_css, _ = self._request("GET", "/style.css")
        self.assertEqual(status_css, 200)

        status_js, _ = self._request("GET", "/app.js")
        self.assertEqual(status_js, 200)

        status_trav, _ = self._request("GET", "/../config/settings.json")
        self.assertIn(status_trav, (403, 404))

    def test_end_to_end_api_workflow(self) -> None:
        status, health = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["database"], "connected")

        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][0]["status"], "implemented")

        # Malformed JSON -> 400
        status, err_json = self._request("POST", "/api/tasks", "{not-json")
        self.assertEqual(status, 400)
        self.assertIn("error", err_json)

        # Validation error -> 400
        status, err_val = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Test",
                "source_type": "url",
                "source_input": "not-a-url",
                "niche": "Gaming highlights",
                "requested_shorts": 2,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("error", err_val)

        # Create valid task -> 201
        status, created_res = self._request(
            "POST",
            "/api/tasks",
            {
                "title": "Test Shorts Batch",
                "instruction": "Extract 2 tech clips",
                "source_type": "url",
                "source_input": "https://example.com/authorized-talk",
                "niche": "Technology content",
                "requested_shorts": 2,
            },
        )
        self.assertEqual(status, 201)
        task_id = created_res["task"]["id"]
        self.assertEqual(created_res["task"]["status"], "queued")

        # Overview reflects real count
        status, ov = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(ov["counts"]["total"], 1)
        self.assertEqual(ov["counts"]["queued"], 1)

        # List + Filter
        status, list_res = self._request("GET", "/api/tasks?status=queued")
        self.assertEqual(status, 200)
        self.assertEqual(len(list_res["tasks"]), 1)

        # Pause -> Resume -> Cancel -> Retry
        status, p_res = self._request("POST", f"/api/tasks/{task_id}/pause", {})
        self.assertEqual(status, 200)
        self.assertEqual(p_res["task"]["status"], "paused")

        # Invalid conflict -> 409
        status, c_err = self._request("POST", f"/api/tasks/{task_id}/pause", {})
        self.assertEqual(status, 409)
        self.assertIn("error", c_err)

        status, r_res = self._request("POST", f"/api/tasks/{task_id}/resume", {})
        self.assertEqual(status, 200)
        self.assertEqual(r_res["task"]["status"], "queued")

        status, x_res = self._request("POST", f"/api/tasks/{task_id}/cancel", {})
        self.assertEqual(status, 200)
        self.assertEqual(x_res["task"]["status"], "cancelled")

        status, rt_res = self._request("POST", f"/api/tasks/{task_id}/retry", {})
        self.assertEqual(status, 200)
        self.assertEqual(rt_res["task"]["status"], "queued")

        # Task details & logs
        status, det = self._request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(det["task"]["id"], task_id)
        self.assertGreaterEqual(len(det["logs"]), 5)

        status, not_found = self._request("GET", "/api/tasks/999999")
        self.assertEqual(status, 404)
        self.assertIn("error", not_found)

        status, logs_res = self._request("GET", "/api/logs?level=WARNING")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(logs_res["logs"]), 2)


if __name__ == "__main__":
    unittest.main()
