"""Automated unit and HTTP API integration tests for YouTubeAgency Phase 7."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from agents.research import DiscoveryValidationError, parse_iso8601_duration
from engine.manager import AgencyManager
from main import DASHBOARD_DIR, create_server
from tests.test_phase1 import _build_test_settings
from tests.test_phase4 import _make_landscape_video


def _mock_youtube_cc_search(query: str, max_results: int) -> list[dict]:
    return [
        {
            "provider": "youtube_cc",
            "external_id": "yt_cc_abc123",
            "title": f"Python {query} Tutorial",
            "channel_name": "OpenTech Channel",
            "source_url": "https://www.youtube.com/watch?v=yt_cc_abc123",
            "duration_seconds": 120.0,
            "license_type": "creativeCommon (CC-BY)",
            "attribution_text": "CC-BY: Python Tutorial by OpenTech Channel",
            "raw": {"license": "creativeCommon"},
        }
    ]


def _mock_archive_fetch(query: str, max_results: int) -> list[dict]:
    return [
        {
            "provider": "archive_org",
            "external_id": "arch_open_001",
            "title": f"Public Domain {query} Clip",
            "channel_name": "Archive Contributor",
            "source_url": "https://archive.org/details/arch_open_001",
            "duration_seconds": 90.0,
            "license_type": "https://creativecommons.org/publicdomain/zero/1.0/",
            "attribution_text": "Public Domain CC0",
            "raw": {"identifier": "arch_open_001"},
        }
    ]


class TestPhase7ResearchUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.sample_dl = _make_landscape_video(self.tmp_dir / "dl_src.mp4", duration_sec=2.0)

        def _mock_download(_url: str, dest_dir: Path) -> Path:
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / "downloaded_cc.mp4"
            shutil.copy2(self.sample_dl, target)
            return target

        self.manager = AgencyManager(
            self.settings,
            youtube_search_fn=_mock_youtube_cc_search,
            archive_fetch_fn=_mock_archive_fetch,
            download_fn=_mock_download,
        )

    def tearDown(self) -> None:
        self.manager.close()
        self._tmp.cleanup()

    def test_parse_iso8601_duration(self) -> None:
        self.assertEqual(parse_iso8601_duration("PT1M25S"), 85.0)
        self.assertEqual(parse_iso8601_duration("PT45S"), 45.0)
        self.assertEqual(parse_iso8601_duration("PT1H2M3S"), 3723.0)
        self.assertEqual(parse_iso8601_duration("invalid"), 0.0)

    def test_discovery_dedup_creators_and_promotion(self) -> None:
        # Add approved creator
        creator = self.manager.add_approved_creator(
            {
                "platform": "YouTube",
                "channel_or_creator_name": "IndieGamingCC",
                "channel_url_or_id": "https://www.youtube.com/@IndieGamingCC",
                "permission_type": "Written Permission",
                "permission_note": "Email permission granted for Python & tech clips",
            }
        )
        self.assertTrue(creator["active_flag"])

        # Search permitted sources
        res1 = self.manager.search_discovery(
            {"query": "python", "niche": "Technology content", "max_results": 5}
        )
        self.assertEqual(res1["inserted_count"], 3)
        self.assertEqual(len(res1["results"]), 3)

        # Duplicate search inserts 0 new rows
        res2 = self.manager.search_discovery(
            {"query": "python", "niche": "Technology content", "max_results": 5}
        )
        self.assertEqual(res2["inserted_count"], 0)

        # Promote YouTube CC candidate with download_now=True
        yt_cand = next(r for r in res1["results"] if r["provider"] == "youtube_cc")
        promoted = self.manager.promote_discovery_result(
            yt_cand["id"], {"requested_shorts": 2, "download_now": True}
        )
        self.assertEqual(promoted["discovery"]["review_status"], "promoted")
        task_id = promoted["task"]["id"]
        src = self.manager.source_validator.get_source_for_task(task_id)
        self.assertEqual(src["authorization_status"], "authorized")
        self.assertEqual(src["validation_status"], "valid")
        self.assertIn("CC-BY", src["license_or_permission_note"])

        # Dismiss archive candidate, cannot promote dismissed
        arch_cand = next(r for r in res1["results"] if r["provider"] == "archive_org")
        self.manager.dismiss_discovery_result(arch_cand["id"])
        with self.assertRaises(DiscoveryValidationError):
            self.manager.promote_discovery_result(arch_cand["id"], {})


class TestPhase7HTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _build_test_settings(self.tmp_dir)
        self.manager = AgencyManager(
            self.settings,
            youtube_search_fn=_mock_youtube_cc_search,
            archive_fetch_fn=_mock_archive_fetch,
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

    def test_discovery_api_endpoints(self) -> None:
        status, settings_res = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings_res["phases"][6]["status"], "implemented")

        status, c_res = self._request(
            "POST",
            "/api/discovery/creators",
            {
                "platform": "YouTube",
                "channel_or_creator_name": "OpenTech",
                "channel_url_or_id": "https://youtube.com/@opentech",
                "permission_type": "CC-BY",
                "permission_note": "Public CC-BY channel",
            },
        )
        self.assertEqual(status, 201)
        creator_id = c_res["creator"]["id"]

        status, list_c = self._request("GET", "/api/discovery/creators")
        self.assertEqual(status, 200)
        self.assertEqual(len(list_c["creators"]), 1)

        status, search_res = self._request(
            "POST",
            "/api/discovery/search",
            {"query": "python", "niche": "Technology content"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(search_res["inserted_count"], 2)

        disc_id = search_res["results"][0]["id"]
        status, prom_res = self._request(
            "POST",
            f"/api/discovery/results/{disc_id}/promote",
            {"requested_shorts": 2, "download_now": False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(prom_res["discovery"]["review_status"], "promoted")

        status, del_res = self._request("DELETE", f"/api/discovery/creators/{creator_id}")
        self.assertEqual(status, 200)
        self.assertEqual(del_res["deleted"], creator_id)


if __name__ == "__main__":
    unittest.main()
