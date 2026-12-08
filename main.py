"""Local HTTP server and REST API entrypoint for YouTubeAgency Phase 1."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import shutil
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from agents.analytics import AnalyticsNotFoundError, AnalyticsValidationError
from agents.analyzer import (
    AnalysisConflictError,
    AnalysisNotFoundError,
    AnalysisValidationError,
)
from agents.clipper import (
    ClipConflictError,
    ClipNotFoundError,
    ClipValidationError,
)
from agents.metadata import (
    MetadataConflictError,
    MetadataNotFoundError,
    MetadataValidationError,
)
from agents.publisher import (
    PublishConflictError,
    PublishNotFoundError,
    PublishValidationError,
)
from agents.research import (
    DiscoveryConflictError,
    DiscoveryNotFoundError,
    DiscoveryValidationError,
)
from engine.manager import AgencyManager, PROJECT_ROOT, load_settings
from engine.pipeline import AutopilotConflictError, AutopilotValidationError
from engine.media_input import SourceNotFoundError, SourceValidationError
from engine.task_queue import (
    TaskNotFoundError,
    TaskTransitionError,
    TaskValidationError,
)
from integrations.ai import (
    OllamaError,
    OllamaResponseError,
    OllamaUnavailableError,
)
from integrations.youtube import (
    YouTubeAuthError,
    YouTubeConfigError,
    YouTubeError,
    YouTubeUploadError,
)

DASHBOARD_DIR = PROJECT_ROOT / "dashboard"
MAX_BODY_BYTES = 1_048_576  # 1 MiB
TASK_DETAIL_RE = re.compile(r"^/api/tasks/(\d+)$")
TASK_ACTION_RE = re.compile(r"^/api/tasks/(\d+)/(pause|resume|cancel|retry)$")
TASK_VALIDATE_RE = re.compile(r"^/api/tasks/(\d+)/validate-source$")
TASK_ANALYZE_RE = re.compile(r"^/api/tasks/(\d+)/analyze$")
TASK_ANALYSIS_RE = re.compile(r"^/api/tasks/(\d+)/analysis$")
TASK_AI_RANK_RE = re.compile(r"^/api/tasks/(\d+)/ai-rank$")
TASK_CLIP_RE = re.compile(r"^/api/tasks/(\d+)/clip$")
TASK_CLIPS_RE = re.compile(r"^/api/tasks/(\d+)/clips$")
TASK_AUTOPILOT_RE = re.compile(r"^/api/tasks/(\d+)/autopilot$")
CLIP_METADATA_RE = re.compile(r"^/api/clips/(\d+)/metadata$")
CLIP_PUBLISH_ACTION_RE = re.compile(r"^/api/clips/(\d+)/(approve|reject|publish)$")
APPROVAL_EMAIL_RE = re.compile(r"^/api/approvals/(\d+)/email-notify$")
CREATOR_DETAIL_RE = re.compile(r"^/api/discovery/creators/(\d+)$")
DISCOVERY_ACTION_RE = re.compile(r"^/api/discovery/results/(\d+)/(dismiss|promote)$")
MOMENT_SELECT_RE = re.compile(r"^/api/moments/(\d+)/select$")
SOURCE_DETAIL_RE = re.compile(r"^/api/sources/(\d+)$")
SOURCE_AUTH_RE = re.compile(r"^/api/sources/(\d+)/authorization$")

mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("image/jpeg", ".jpg")


class AgencyHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server bound to 127.0.0.1 carrying shared manager state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        manager: AgencyManager,
        dashboard_dir: Path,
        quiet: bool = False,
    ) -> None:
        self.manager = manager
        self.dashboard_dir = dashboard_dir.resolve()
        self.quiet = quiet
        super().__init__(server_address, handler_class)


class AgencyRequestHandler(BaseHTTPRequestHandler):
    """Serves static dashboard assets and Phase 1 JSON API endpoints."""

    server_version = "YouTubeAgency/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(format, *args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status_code: int, error_message: str) -> None:
        self._send_json(status_code, {"error": error_message})

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            return {}
        try:
            content_length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc

        if content_length < 0 or content_length > MAX_BODY_BYTES:
            raise ValueError("Request body size is out of allowed bounds.")
        if content_length == 0:
            return {}

        raw_bytes = self.rfile.read(content_length)
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Request body must be valid UTF-8 JSON.") from exc

        if not isinstance(decoded, dict):
            raise ValueError("JSON body must be an object.")
        return decoded

    def _serve_static(self, url_path: str) -> None:
        dashboard_root: Path = self.server.dashboard_dir  # type: ignore[attr-defined]
        rel_path = "index.html" if url_path in ("/", "") else url_path.lstrip("/")
        candidate = (dashboard_root / rel_path).resolve()

        try:
            candidate.relative_to(dashboard_root)
        except ValueError:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Access denied.")
            return

        if not candidate.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "File not found.")
            return

        mime_type, _ = mimetypes.guess_type(str(candidate))
        content_type = mime_type or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type = f"{content_type}; charset=utf-8"

        data = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _serve_media_preview(self, url_path: str) -> None:
        manager: AgencyManager = self.server.manager  # type: ignore[attr-defined]
        if url_path.startswith("/media/exports/"):
            base_dir = manager.clipper.exports_dir.resolve()
            rel = unquote(url_path[len("/media/exports/") :]).lstrip("/")
        elif url_path.startswith("/media/thumbnails/"):
            base_dir = manager.clipper.thumbnails_dir.resolve()
            rel = unquote(url_path[len("/media/thumbnails/") :]).lstrip("/")
        else:
            self._send_error_json(HTTPStatus.NOT_FOUND, "Media endpoint not found.")
            return

        candidate = (base_dir / rel).resolve()
        try:
            candidate.relative_to(base_dir)
        except ValueError:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Access denied.")
            return

        if not candidate.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "Media file not found.")
            return

        mime_type, _ = mimetypes.guess_type(str(candidate))
        content_type = mime_type or "application/octet-stream"
        size = candidate.stat().st_size
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with candidate.open("rb") as handle:
            shutil.copyfileobj(handle, self.wfile)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        manager: AgencyManager = self.server.manager  # type: ignore[attr-defined]

        if path.startswith("/media/"):
            self._serve_media_preview(path)
            return

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/health":
                self._send_json(HTTPStatus.OK, manager.get_health())
                return

            if path == "/api/ai/status":
                self._send_json(HTTPStatus.OK, manager.get_ai_status())
                return

            if path == "/api/youtube/status":
                self._send_json(HTTPStatus.OK, manager.get_youtube_status())
                return

            if path == "/api/publishing":
                self._send_json(HTTPStatus.OK, manager.list_publishing())
                return

            if path == "/api/analytics":
                self._send_json(HTTPStatus.OK, manager.get_analytics())
                return

            if path == "/api/email/settings":
                self._send_json(HTTPStatus.OK, manager.get_email_settings())
                return

            if path == "/api/approvals/action":
                token = query.get("token", [""])[0]
                action = query.get("action", [""])[0]
                try:
                    res = manager.process_approval_token(token, action)
                    up = res["upload"]
                    sched = up.get("scheduled_publish_at") or "Immediate when connected"
                    html_page = (
                        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>YouTubeAgency Approval</title></head>"
                        "<body style='font-family:Segoe UI,sans-serif;background:#0f1318;color:#e6edf3;padding:32px;'>"
                        "<div style='max-width:520px;margin:0 auto;background:#161c24;border:1px solid #2a3442;border-radius:10px;padding:24px;'>"
                        f"<h2 style='margin-top:0;'>Decision Recorded: {up['approval_status'].upper()}</h2>"
                        f"<p><strong>Clip:</strong> {res['title']}</p>"
                        f"<p><strong>Status:</strong> {up['approval_status']} ({up['effective_status']})</p>"
                        f"<p><strong>Scheduled Upload:</strong> {sched}</p>"
                        "<p><a href='/' style='color:#38bdf8;'>Return to YouTubeAgency Dashboard</a></p>"
                        "</div></body></html>"
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_page)))
                    self.end_headers()
                    self.wfile.write(html_page)
                except PublishValidationError as exc:
                    err_page = (
                        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Approval Error</title></head>"
                        "<body style='font-family:Segoe UI,sans-serif;background:#0f1318;color:#fca5a5;padding:32px;'>"
                        f"<div style='max-width:520px;margin:0 auto;background:#161c24;border:1px solid #ef4444;border-radius:10px;padding:24px;'>"
                        f"<h2>Approval Action Failed</h2><p>{exc}</p>"
                        "<p><a href='/' style='color:#38bdf8;'>Return to Dashboard</a></p></div></body></html>"
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.BAD_REQUEST)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(err_page)))
                    self.end_headers()
                    self.wfile.write(err_page)
                return

            if path == "/api/discovery/creators":
                self._send_json(HTTPStatus.OK, {"creators": manager.list_approved_creators()})
                return

            if path == "/api/discovery/results":
                review_status = query.get("review_status", [None])[0]
                limit_raw = query.get("limit", ["100"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise DiscoveryValidationError("limit must be an integer.") from exc
                self._send_json(
                    HTTPStatus.OK,
                    {"results": manager.list_discovery_results(review_status=review_status, limit=limit)},
                )
                return

            if path == "/api/overview":
                self._send_json(HTTPStatus.OK, manager.get_overview())
                return

            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, manager.get_public_settings())
                return

            if path == "/api/tasks":
                status_filter = query.get("status", [None])[0]
                limit_raw = query.get("limit", ["100"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise TaskValidationError("limit must be an integer.") from exc
                tasks = manager.list_tasks(status=status_filter, limit=limit)
                self._send_json(HTTPStatus.OK, {"tasks": tasks})
                return

            detail_match = TASK_DETAIL_RE.match(path)
            if detail_match:
                task_id = int(detail_match.group(1))
                details = manager.get_task_with_logs(task_id)
                self._send_json(HTTPStatus.OK, details)
                return

            if path == "/api/sources":
                task_id_raw = query.get("task_id", [None])[0]
                auth_filter = query.get("authorization_status", [None])[0]
                val_filter = query.get("validation_status", [None])[0]
                limit_raw = query.get("limit", ["100"])[0]
                try:
                    task_id = int(task_id_raw) if task_id_raw is not None else None
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise SourceValidationError("task_id and limit must be integers.") from exc
                result = manager.list_sources(
                    task_id=task_id,
                    authorization_status=auth_filter,
                    validation_status=val_filter,
                    limit=limit,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            source_match = SOURCE_DETAIL_RE.match(path)
            if source_match:
                source_id = int(source_match.group(1))
                source = manager.get_source(source_id)
                self._send_json(HTTPStatus.OK, {"source": source})
                return

            analysis_match = TASK_ANALYSIS_RE.match(path)
            if analysis_match:
                task_id = int(analysis_match.group(1))
                analysis_data = manager.get_task_analysis(task_id)
                self._send_json(HTTPStatus.OK, analysis_data)
                return

            clips_match = TASK_CLIPS_RE.match(path)
            if clips_match:
                task_id = int(clips_match.group(1))
                clips_data = manager.list_task_clips(task_id)
                self._send_json(HTTPStatus.OK, clips_data)
                return

            if path == "/api/exports":
                status_filter = query.get("status", [None])[0]
                limit_raw = query.get("limit", ["100"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise ClipValidationError("limit must be an integer.") from exc
                self._send_json(HTTPStatus.OK, manager.list_exports(status=status_filter, limit=limit))
                return

            clip_meta_match = CLIP_METADATA_RE.match(path)
            if clip_meta_match:
                clip_id = int(clip_meta_match.group(1))
                self._send_json(HTTPStatus.OK, manager.get_clip_metadata(clip_id))
                return

            if path == "/api/logs":
                level = query.get("level", [None])[0]
                task_id_raw = query.get("task_id", [None])[0]
                limit_raw = query.get("limit", ["100"])[0]
                try:
                    task_id = int(task_id_raw) if task_id_raw is not None else None
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise TaskValidationError("task_id and limit must be integers.") from exc
                logs = manager.list_logs(level=level, task_id=task_id, limit=limit)
                self._send_json(HTTPStatus.OK, {"logs": logs})
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "API endpoint not found.")
        except (TaskNotFoundError, SourceNotFoundError, AnalysisNotFoundError, ClipNotFoundError, MetadataNotFoundError, DiscoveryNotFoundError, AnalyticsNotFoundError) as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except (TaskValidationError, SourceValidationError, AnalysisValidationError, ClipValidationError, MetadataValidationError, DiscoveryValidationError, AnalyticsValidationError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            manager.log_event("ERROR", "HTTPServer", f"Unhandled GET error on {path}: {exc}")
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error.")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        manager: AgencyManager = self.server.manager  # type: ignore[attr-defined]

        if not path.startswith("/api/"):
            self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "POST is only supported on /api/ endpoints.")
            return

        try:
            if path == "/api/tasks":
                payload = self._read_json_body()
                task = manager.create_task(payload)
                self._send_json(HTTPStatus.CREATED, {"task": task})
                return

            action_match = TASK_ACTION_RE.match(path)
            if action_match:
                task_id = int(action_match.group(1))
                action = action_match.group(2)
                task = manager.perform_task_action(task_id, action)
                self._send_json(HTTPStatus.OK, {"task": task})
                return

            validate_task_match = TASK_VALIDATE_RE.match(path)
            if validate_task_match:
                task_id = int(validate_task_match.group(1))
                payload = self._read_json_body()
                source = manager.validate_task_source(task_id, payload)
                self._send_json(HTTPStatus.OK, {"source": source})
                return

            analyze_task_match = TASK_ANALYZE_RE.match(path)
            if analyze_task_match:
                task_id = int(analyze_task_match.group(1))
                payload = self._read_json_body()
                model_name = payload.get("model_name")
                sync = bool(payload.get("sync", False))
                result = manager.start_task_analysis(task_id, model_name=model_name, sync=sync)
                code = HTTPStatus.OK if result.get("mode") == "sync" else HTTPStatus.ACCEPTED
                self._send_json(code, result)
                return

            ai_rank_match = TASK_AI_RANK_RE.match(path)
            if ai_rank_match:
                task_id = int(ai_rank_match.group(1))
                payload = self._read_json_body()
                apply_sel = bool(payload.get("apply_selection", True))
                result = manager.ai_rank_task_moments(task_id, apply_selection=apply_sel)
                self._send_json(HTTPStatus.OK, result)
                return

            clip_meta_match = CLIP_METADATA_RE.match(path)
            if clip_meta_match:
                clip_id = int(clip_meta_match.group(1))
                metadata = manager.generate_clip_metadata(clip_id)
                self._send_json(HTTPStatus.OK, {"metadata": metadata})
                return

            clip_pub_match = CLIP_PUBLISH_ACTION_RE.match(path)
            if clip_pub_match:
                clip_id = int(clip_pub_match.group(1))
                pub_action = clip_pub_match.group(2)
                payload = self._read_json_body()
                if pub_action == "approve":
                    upload = manager.approve_clip(clip_id, payload)
                elif pub_action == "reject":
                    upload = manager.reject_clip(clip_id, payload)
                else:
                    upload = manager.publish_clip(clip_id, payload)
                self._send_json(HTTPStatus.OK, {"upload": upload})
                return

            if path == "/api/youtube/connect":
                status = manager.connect_youtube()
                self._send_json(HTTPStatus.OK, status)
                return

            if path == "/api/youtube/disconnect":
                status = manager.disconnect_youtube()
                self._send_json(HTTPStatus.OK, status)
                return

            if path == "/api/analytics/sync":
                payload = self._read_json_body()
                self._send_json(HTTPStatus.OK, manager.sync_analytics(payload))
                return

            if path == "/api/analytics/optimize":
                self._send_json(HTTPStatus.OK, manager.generate_optimization_insights())
                return

            if path == "/api/sync":
                self._send_json(HTTPStatus.OK, manager.sync_agency_state())
                return

            if path == "/api/scheduler/run":
                payload = self._read_json_body()
                self._send_json(HTTPStatus.OK, manager.run_scheduler(now_iso=payload.get("now_iso")))
                return

            if path == "/api/approvals/action":
                payload = self._read_json_body()
                res = manager.process_approval_token(
                    str(payload.get("token") or ""),
                    str(payload.get("action") or ""),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            email_match = APPROVAL_EMAIL_RE.match(path)
            if email_match:
                upload_id = int(email_match.group(1))
                self._send_json(HTTPStatus.OK, manager.send_approval_email(upload_id))
                return

            if path == "/api/email/test":
                self._send_json(HTTPStatus.OK, manager.send_test_approval_email())
                return

            if path == "/api/email/settings":
                payload = self._read_json_body()
                self._send_json(HTTPStatus.OK, manager.update_email_settings(payload))
                return

            autopilot_match = TASK_AUTOPILOT_RE.match(path)
            if autopilot_match:
                task_id = int(autopilot_match.group(1))
                payload = self._read_json_body()
                result = manager.start_task_autopilot(
                    task_id,
                    whisper_model=payload.get("whisper_model"),
                    captions_enabled=bool(payload.get("captions_enabled", True)),
                    sync=bool(payload.get("sync", False)),
                )
                code = HTTPStatus.OK if result.get("mode") == "sync" else HTTPStatus.ACCEPTED
                self._send_json(code, result)
                return

            if path == "/api/discovery/creators":
                payload = self._read_json_body()
                creator = manager.add_approved_creator(payload)
                self._send_json(HTTPStatus.CREATED, {"creator": creator})
                return

            if path == "/api/discovery/search":
                payload = self._read_json_body()
                result = manager.search_discovery(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            disc_match = DISCOVERY_ACTION_RE.match(path)
            if disc_match:
                disc_id = int(disc_match.group(1))
                disc_action = disc_match.group(2)
                payload = self._read_json_body()
                if disc_action == "dismiss":
                    res = manager.dismiss_discovery_result(disc_id)
                    self._send_json(HTTPStatus.OK, {"discovery": res})
                else:
                    res = manager.promote_discovery_result(disc_id, payload)
                    self._send_json(HTTPStatus.OK, res)
                return

            clip_task_match = TASK_CLIP_RE.match(path)
            if clip_task_match:
                task_id = int(clip_task_match.group(1))
                payload = self._read_json_body()
                raw_moment_id = payload.get("moment_id")
                moment_id: int | None = None
                if raw_moment_id is not None and raw_moment_id != "":
                    if isinstance(raw_moment_id, bool):
                        raise ClipValidationError("moment_id must be an integer.")
                    try:
                        moment_id = int(raw_moment_id)
                    except (TypeError, ValueError) as exc:
                        raise ClipValidationError("moment_id must be an integer.") from exc
                captions_enabled = bool(payload.get("captions_enabled", True))
                sync = bool(payload.get("sync", False))
                result = manager.start_task_clipping(
                    task_id,
                    moment_id=moment_id,
                    captions_enabled=captions_enabled,
                    sync=sync,
                )
                code = HTTPStatus.OK if result.get("mode") == "sync" else HTTPStatus.ACCEPTED
                self._send_json(code, result)
                return

            moment_select_match = MOMENT_SELECT_RE.match(path)
            if moment_select_match:
                moment_id = int(moment_select_match.group(1))
                payload = self._read_json_body()
                moment = manager.set_moment_selected(moment_id, payload)
                self._send_json(HTTPStatus.OK, {"moment": moment})
                return

            if path == "/api/sources/validate":
                payload = self._read_json_body()
                source = manager.validate_source(payload)
                self._send_json(HTTPStatus.CREATED, {"source": source})
                return

            source_auth_match = SOURCE_AUTH_RE.match(path)
            if source_auth_match:
                source_id = int(source_auth_match.group(1))
                payload = self._read_json_body()
                source = manager.update_source_authorization(source_id, payload)
                self._send_json(HTTPStatus.OK, {"source": source})
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "API endpoint not found.")
        except (AnalysisConflictError, ClipConflictError, MetadataConflictError, PublishConflictError, DiscoveryConflictError, AutopilotConflictError) as exc:
            self._send_error_json(HTTPStatus.CONFLICT, str(exc))
        except OllamaUnavailableError as exc:
            self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        except (OllamaResponseError, OllamaError, YouTubeUploadError) as exc:
            self._send_error_json(HTTPStatus.BAD_GATEWAY, str(exc))
        except (YouTubeConfigError, YouTubeAuthError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except ValueError as exc:
            if isinstance(exc, TaskTransitionError):
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
            else:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except (TaskNotFoundError, SourceNotFoundError, AnalysisNotFoundError, ClipNotFoundError, MetadataNotFoundError, PublishNotFoundError, DiscoveryNotFoundError, AnalyticsNotFoundError) as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except Exception as exc:
            manager.log_event("ERROR", "HTTPServer", f"Unhandled POST error on {path}: {exc}")
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error.")

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        manager: AgencyManager = self.server.manager  # type: ignore[attr-defined]

        if not path.startswith("/api/"):
            self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "PUT is only supported on /api/ endpoints.")
            return

        try:
            clip_meta_match = CLIP_METADATA_RE.match(path)
            if clip_meta_match:
                clip_id = int(clip_meta_match.group(1))
                payload = self._read_json_body()
                metadata = manager.update_clip_metadata(clip_id, payload)
                self._send_json(HTTPStatus.OK, {"metadata": metadata})
                return

            if path == "/api/email/settings":
                payload = self._read_json_body()
                self._send_json(HTTPStatus.OK, manager.update_email_settings(payload))
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "API endpoint not found.")
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except MetadataNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except Exception as exc:
            manager.log_event("ERROR", "HTTPServer", f"Unhandled PUT error on {path}: {exc}")
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error.")

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        manager: AgencyManager = self.server.manager  # type: ignore[attr-defined]

        if not path.startswith("/api/"):
            self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "DELETE is only supported on /api/ endpoints.")
            return

        try:
            creator_match = CREATOR_DETAIL_RE.match(path)
            if creator_match:
                creator_id = int(creator_match.group(1))
                manager.delete_approved_creator(creator_id)
                self._send_json(HTTPStatus.OK, {"deleted": creator_id})
                return
            self._send_error_json(HTTPStatus.NOT_FOUND, "API endpoint not found.")
        except DiscoveryNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except Exception as exc:
            manager.log_event("ERROR", "HTTPServer", f"Unhandled DELETE error on {path}: {exc}")
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error.")


def create_server(
    manager: AgencyManager,
    dashboard_dir: Path = DASHBOARD_DIR,
    host: str = "127.0.0.1",
    port: int = 8000,
    quiet: bool = False,
) -> AgencyHTTPServer:
    """Create a local-only HTTP server strictly bound to 127.0.0.1."""
    if host != "127.0.0.1":
        raise ValueError("Server host is strictly restricted to 127.0.0.1.")
    return AgencyHTTPServer(
        (host, int(port)),
        AgencyRequestHandler,
        manager=manager,
        dashboard_dir=dashboard_dir,
        quiet=quiet,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="YouTubeAgency Phase 1 local server")
    parser.add_argument("--port", type=int, default=None, help="Override local port")
    parser.add_argument(
        "--settings",
        type=str,
        default=None,
        help="Optional path to settings.json",
    )
    args = parser.parse_args()

    settings = load_settings(args.settings)
    server_cfg = settings.get("server", {})
    host = str(server_cfg.get("host", "127.0.0.1"))
    if host != "127.0.0.1":
        raise ValueError("Configured server.host must be 127.0.0.1 for local-only operation.")

    port = int(args.port) if args.port is not None else int(server_cfg.get("port", 8000))
    settings.setdefault("server", {})["port"] = port
    manager = AgencyManager(settings)
    manager.log_event(
        "INFO",
        "System",
        f"YouTubeAgency Phase {settings.get('phase', 2)} server starting on http://{host}:{port}",
    )

    stop_scheduler = threading.Event()

    def _scheduler_loop() -> None:
        while not stop_scheduler.wait(30.0):
            try:
                manager.run_scheduler()
            except Exception:
                pass

    sched_thread = threading.Thread(target=_scheduler_loop, name="youtube-scheduler", daemon=True)
    sched_thread.start()

    httpd = create_server(manager=manager, dashboard_dir=DASHBOARD_DIR, host=host, port=port)
    print(f"YouTubeAgency Phase 1 running at http://{host}:{port} (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down YouTubeAgency...")
    finally:
        stop_scheduler.set()
        sched_thread.join(timeout=2)
        manager.log_event("INFO", "System", "YouTubeAgency server stopped.")
        httpd.server_close()
        manager.close()


if __name__ == "__main__":
    main()
