"""Automated unit and HTTP API tests for Scheduled Upload Time and Email Approve/Reject."""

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
from tests.test_phase6 import _FakeFlow, _FakeInsertRequest, _configure_yt_paths


class _FakeSchedYouTubeService:
    def __init__(self, video_id: str = "yt_sched_555") -> None:
        self._video_id = video_id

    def channels(self):
        class _Channels:
            def list(self, part: str, mine: bool):
                class _Exec:
                    def execute(self):
                        return {"items": [{"id": "UC_SCHED", "snippet": {"title": "Sched Channel"}}]}

                return _Exec()

        return _Channels()

    def videos(self):
        outer = self

        class _Videos:
            def insert(self, part: str, body: dict, media_body: object):
                return _FakeInsertRequest(outer._video_id)

        return _Videos()


class TestEmailAndSchedule(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _configure_yt_paths(_build_test_settings(self.tmp_dir), self.tmp_dir)
        self.settings["storage"]["media_outbox"] = str(self.tmp_dir / "media" / "outbox")
        self.settings["processing"]["analysis_min_clip_seconds"] = 3
        secret_path = Path(self.settings["youtube"]["client_secret_path"])
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_text('{"installed":{"client_id":"x"}}', encoding="utf-8")

        self.video_path = _make_landscape_video(self.tmp_dir / "sched_src.mp4", duration_sec=4.0)
        self.manager = AgencyManager(
            self.settings,
            transcribe_fn=_mock_whisper_4s,
            ai_transport_fn=_make_mock_ollama_transport(),
            youtube_service_factory=lambda _creds: _FakeSchedYouTubeService(),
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

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(raw) if "application/json" in ctype else raw)
        except HTTPError as err:
            raw = err.read().decode("utf-8")
            ctype = err.headers.get("Content-Type", "")
            return err.code, (json.loads(raw) if "application/json" in ctype else raw)

    def test_scheduled_upload_and_email_approval_tokens(self) -> None:
        self.manager.connect_youtube()

        # 1. Verify default owner email is touseefpanjtan52@gmail.com and PUT/POST /api/email/settings
        status, email_cfg = self._request("GET", "/api/email/settings")
        self.assertEqual(status, 200)
        self.assertEqual(email_cfg["approval_email_to"], "touseefpanjtan52@gmail.com")
        self.assertFalse(email_cfg["smtp_pass_configured"])

        status, put_cfg = self._request(
            "PUT",
            "/api/email/settings",
            {"approval_email_to": "touseefpanjtan52@gmail.com", "smtp_port": 587},
        )
        self.assertEqual(status, 200)
        self.assertEqual(put_cfg["approval_email_to"], "touseefpanjtan52@gmail.com")

        status, post_cfg = self._request(
            "POST",
            "/api/email/settings",
            {"approval_email_to": "touseefpanjtan52@gmail.com"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(post_cfg["approval_email_to"], "touseefpanjtan52@gmail.com")

        status, test_email = self._request("POST", "/api/email/test", {})
        self.assertEqual(status, 200)
        self.assertEqual(test_email["recipient"], "touseefpanjtan52@gmail.com")
        self.assertEqual(test_email["smtp_status"], "outbox_only_missing_smtp_pass")

        # 2. Create scheduled task -> Autopilot (auto-generates outbox email)
        future_iso = "2099-01-01T12:00:00Z"
        status, t_res = self._request(
            "POST",
            "/api/tasks",
            {
                "instruction": "Scheduled autopilot short",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 1,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner sample",
                "scheduled_publish_at": future_iso,
            },
        )
        self.assertEqual(status, 201)
        task_id = t_res["task"]["id"]
        self.assertEqual(t_res["task"]["schedule_status"], "scheduled")

        self.manager.start_task_autopilot(task_id, sync=True)
        _, pub = self._request("GET", "/api/publishing")
        item = pub["items"][0]
        upload_id = item["upload_id"]
        approve_tok = item["approve_token"]
        reject_tok = item["reject_token"]
        self.assertEqual(item["approval_status"], "pending_review")
        self.assertEqual(item["scheduled_publish_at"], future_iso)

        # 2. Send approval email -> writes outbox .html & .eml addressed to touseefpanjtan52@gmail.com
        status, email_res = self._request("POST", f"/api/approvals/{upload_id}/email-notify", {})
        self.assertEqual(status, 200)
        self.assertEqual(email_res["recipient"], "touseefpanjtan52@gmail.com")
        self.assertEqual(email_res["smtp_status"], "outbox_only_missing_smtp_pass")
        self.assertTrue(Path(email_res["outbox_html"]).is_file())
        self.assertTrue(Path(email_res["outbox_eml"]).is_file())

        # 3. Click Approve link (GET /api/approvals/action?token=...&action=approve)
        status, html_resp = self._request(
            "GET", f"/api/approvals/action?token={approve_tok}&action=approve"
        )
        self.assertEqual(status, 200)
        self.assertIn("APPROVED", html_resp)

        # Reusing token must fail (400)
        status_reuse, _ = self._request(
            "GET", f"/api/approvals/action?token={approve_tok}&action=approve"
        )
        self.assertEqual(status_reuse, 400)

        # 4. Scheduler before due time does NOT upload early
        status, sched_early = self._request(
            "POST", "/api/scheduler/run", {"now_iso": "2026-12-06T12:00:00Z"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(sched_early["uploaded"], 0)
        self.assertEqual(sched_early["still_scheduled"], 1)

        # 5. Scheduler once due time arrives DOES upload
        status, sched_due = self._request(
            "POST", "/api/scheduler/run", {"now_iso": "2099-01-01T12:05:00Z"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(sched_due["uploaded"], 1)

        # 6. Verify reject token on a fresh clip
        t2 = self.manager.create_task(
            {
                "instruction": "Reject token test",
                "source_type": "local_file",
                "source_input": str(self.video_path),
                "niche": "Technology content",
                "requested_shorts": 1,
                "authorization_status": "authorized",
                "license_or_permission_note": "Owner sample",
            }
        )
        self.manager.start_task_autopilot(t2["id"], sync=True)
        _, pub2 = self._request("GET", "/api/publishing")
        rej_item = next(i for i in pub2["items"] if i["task_id"] == t2["id"])
        status_rej, rej_html = self._request(
            "GET", f"/api/approvals/action?token={rej_item['reject_token']}&action=reject"
        )
        self.assertEqual(status_rej, 200)
        self.assertIn("REJECTED", rej_html)


if __name__ == "__main__":
    unittest.main()
