"""Manager coordinator for YouTubeAgency Phase 1."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
import shutil
import threading
from typing import Any, Callable

from agents.analytics import (
    AnalyticsAgent,
    AnalyticsNotFoundError,
    AnalyticsValidationError,
)
from agents.analyzer import (
    AnalysisConflictError,
    AnalysisNotFoundError,
    AnalysisValidationError,
    VideoAnalyzer,
)
from agents.clipper import (
    ClipConflictError,
    ClipNotFoundError,
    ClipValidationError,
    VideoClipper,
)
from agents.metadata import (
    ContentIntelligenceAgent,
    MetadataConflictError,
    MetadataNotFoundError,
    MetadataValidationError,
)
from agents.publisher import (
    PublishConflictError,
    PublishingAgent,
    PublishNotFoundError,
    PublishValidationError,
)
from agents.research import (
    DiscoveryConflictError,
    DiscoveryNotFoundError,
    DiscoveryValidationError,
    ResearchAgent,
)
from engine.db import Database, utc_now_iso
from engine.pipeline import (
    AutopilotConflictError,
    AutopilotPipeline,
    AutopilotValidationError,
)
from engine.media_input import (
    DEFAULT_VIDEO_EXTENSIONS,
    SourceNotFoundError,
    SourceValidationError,
    SourceValidator,
)
from engine.task_queue import (
    TaskNotFoundError,
    TaskQueue,
    TaskTransitionError,
    TaskValidationError,
)
from integrations.ai import (
    OllamaClient,
    OllamaError,
    OllamaResponseError,
    OllamaUnavailableError,
)
from integrations.email_notifier import EmailNotifier
from integrations.youtube import (
    DEFAULT_YOUTUBE_SCOPES,
    YouTubeAuthError,
    YouTubeClient,
    YouTubeConfigError,
    YouTubeError,
    YouTubeUploadError,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.json"
VALID_LOG_LEVELS = ("INFO", "WARNING", "ERROR")


def _ensure_first_run_scaffold(settings_path: Path) -> None:
    """Create required runtime directories and copy settings.example.json if needed."""
    for rel_dir in (
        "config",
        "database",
        "media/incoming",
        "media/processing",
        "media/outbox",
        "logs",
    ):
        (PROJECT_ROOT / rel_dir).mkdir(parents=True, exist_ok=True)

    if not settings_path.exists():
        example_path = settings_path.parent / "settings.example.json"
        if example_path.exists():
            shutil.copyfile(example_path, settings_path)


def load_settings(settings_path: Path | str | None = None) -> dict[str, Any]:
    """Load configuration from JSON on disk."""
    path = Path(settings_path) if settings_path else DEFAULT_SETTINGS_PATH
    if settings_path is None:
        _ensure_first_run_scaffold(path)
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _configure_file_logger(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger_name = f"youtube_agency.{log_path.resolve()}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        handler = logging.FileHandler(log_path, encoding="utf-8")
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


class AgencyManager:
    """Coordinates persistence, task queue operations, activity logs, and system state."""

    def __init__(
        self,
        settings: dict[str, Any],
        transcribe_fn: Callable[[Path, str], dict[str, Any]] | None = None,
        ai_transport_fn: Callable[[str, str, dict[str, Any] | None, float], tuple[int, dict[str, Any]]] | None = None,
        youtube_service_factory: Callable[[Any], Any] | None = None,
        youtube_flow_factory: Callable[[Path, tuple[str, ...]], Any] | None = None,
        archive_fetch_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        youtube_search_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        download_fn: Callable[[str, Path], Path] | None = None,
    ) -> None:
        self.settings = copy.deepcopy(settings)
        storage = self.settings["storage"]

        self.workspace_root = Path(storage["workspace_root"])
        self.db = Database(storage["database_path"])
        self.db.initialize()

        self.log_file = Path(storage["log_file"])
        self._file_logger = _configure_file_logger(self.log_file)

        processing = self.settings.get("processing", {})
        ffmpeg_cfg = self.settings.get("ffmpeg", {})
        ai_cfg = self.settings.get("ai", {})
        self.queue = TaskQueue(
            db=self.db,
            allowed_niches=self.settings.get("niches", []),
            max_shorts_per_task=int(processing.get("max_shorts_per_task", 10)),
        )
        self.source_validator = SourceValidator(
            db=self.db,
            incoming_dir=Path(storage["media_incoming"]),
            ffprobe_bin=str(ffmpeg_cfg.get("ffprobe_bin", "ffprobe")),
            supported_extensions=processing.get(
                "supported_video_extensions", DEFAULT_VIDEO_EXTENSIONS
            ),
            min_free_disk_gb=float(storage.get("min_free_disk_gb", 5.0)),
            ffprobe_timeout=int(processing.get("ffprobe_timeout_seconds", 15)),
            url_timeout=int(processing.get("url_timeout_seconds", 5)),
        )
        default_whisper_dir = self.workspace_root / "models" / "whisper"
        self._processing_lock = threading.Lock()
        self.analyzer = VideoAnalyzer(
            db=self.db,
            processing_dir=Path(storage["media_processing"]),
            whisper_models_dir=Path(storage.get("models_whisper", default_whisper_dir)),
            ffmpeg_bin=str(ffmpeg_cfg.get("ffmpeg_bin", "ffmpeg")),
            default_model=str(ai_cfg.get("whisper_model", "base")),
            allowed_models=ai_cfg.get("whisper_models_allowed", ["tiny", "base", "small"]),
            fp16=bool(ai_cfg.get("whisper_fp16", False)),
            min_free_disk_gb=float(storage.get("min_free_disk_gb", 5.0)),
            ffmpeg_timeout=int(processing.get("ffmpeg_audio_timeout_seconds", 120)),
            min_clip_seconds=float(processing.get("analysis_min_clip_seconds", 15)),
            max_clip_seconds=float(processing.get("analysis_max_clip_seconds", 58)),
            target_clip_seconds=float(processing.get("analysis_target_clip_seconds", 35)),
            transcribe_fn=transcribe_fn,
            job_lock=self._processing_lock,
        )
        self.clipper = VideoClipper(
            db=self.db,
            processing_dir=Path(storage["media_processing"]),
            exports_dir=Path(storage["media_exports"]),
            thumbnails_dir=Path(storage["media_thumbnails"]),
            ffmpeg_bin=str(ffmpeg_cfg.get("ffmpeg_bin", "ffmpeg")),
            ffprobe_bin=str(ffmpeg_cfg.get("ffprobe_bin", "ffprobe")),
            export_width=int(ffmpeg_cfg.get("export_width", 1080)),
            export_height=int(ffmpeg_cfg.get("export_height", 1920)),
            video_preset=str(ffmpeg_cfg.get("video_preset", "veryfast")),
            video_crf=int(ffmpeg_cfg.get("video_crf", 23)),
            audio_bitrate=str(ffmpeg_cfg.get("audio_bitrate", "128k")),
            min_free_disk_gb=float(storage.get("min_free_disk_gb", 5.0)),
            render_timeout=int(ffmpeg_cfg.get("ffmpeg_render_timeout_seconds", 300)),
            job_lock=self._processing_lock,
        )
        self.ai_client = OllamaClient(
            base_url=str(ai_cfg.get("ollama_base_url", "http://127.0.0.1:11434")),
            model=str(ai_cfg.get("ollama_model", "qwen2.5-coder:3b")),
            timeout=int(ai_cfg.get("ollama_timeout_seconds", 90)),
            keep_alive=str(ai_cfg.get("ollama_keep_alive", "2m")),
            temperature=float(ai_cfg.get("ollama_temperature", 0.2)),
            transport_fn=ai_transport_fn,
        )
        self.metadata_agent = ContentIntelligenceAgent(
            db=self.db,
            ai_client=self.ai_client,
            job_lock=self._processing_lock,
        )
        yt_cfg = self.settings.get("youtube", {})
        self.youtube_client = YouTubeClient(
            client_secret_path=Path(
                yt_cfg.get("client_secret_path", self.workspace_root / "config" / "youtube_client_secret.json")
            ),
            token_path=Path(
                yt_cfg.get("token_path", self.workspace_root / "config" / "youtube_token.json")
            ),
            scopes=yt_cfg.get("scopes", DEFAULT_YOUTUBE_SCOPES),
            service_factory=youtube_service_factory,
            flow_factory=youtube_flow_factory,
        )
        self.publisher = PublishingAgent(
            db=self.db,
            youtube_client=self.youtube_client,
            job_lock=self._processing_lock,
        )
        self.research_agent = ResearchAgent(
            db=self.db,
            task_queue=self.queue,
            youtube_client=self.youtube_client,
            incoming_dir=Path(storage["media_incoming"]),
            ffprobe_bin=str(ffmpeg_cfg.get("ffprobe_bin", "ffprobe")),
            min_free_disk_gb=float(storage.get("min_free_disk_gb", 5.0)),
            job_lock=self._processing_lock,
            archive_fetch_fn=archive_fetch_fn,
            youtube_search_fn=youtube_search_fn,
            download_fn=download_fn,
        )
        self.analytics_agent = AnalyticsAgent(
            db=self.db,
            youtube_client=self.youtube_client,
        )
        self.email_notifier = EmailNotifier(
            email_cfg=self.settings.get("email", {}),
            outbox_dir=Path(storage.get("media_outbox", self.workspace_root / "media" / "outbox")),
        )
        self.autopilot = AutopilotPipeline(self, download_fn=download_fn)
        self._analysis_threads: list[threading.Thread] = []
        self._clip_threads: list[threading.Thread] = []
        recovered = self.analyzer.recover_stale_runs()
        if recovered:
            self.log_event(
                "WARNING",
                "Analyzer",
                f"Recovered {recovered} interrupted analysis run(s) from previous session.",
            )
        recovered_clips = self.clipper.recover_stale_clips()
        if recovered_clips:
            self.log_event(
                "WARNING",
                "Clipper",
                f"Recovered {recovered_clips} interrupted clip render(s) from previous session.",
            )

    def close(self) -> None:
        """Wait briefly for active worker threads and close file logger handlers cleanly."""
        self.autopilot.join_all(timeout=15)
        for thread in list(self._analysis_threads) + list(self._clip_threads):
            if thread.is_alive():
                thread.join(timeout=15)
        for handler in list(self._file_logger.handlers):
            handler.close()
            self._file_logger.removeHandler(handler)

    def log_event(
        self,
        level: str,
        component: str,
        message: str,
        task_id: int | None = None,
    ) -> dict[str, Any]:
        """Write an activity log entry to both SQLite and the persistent log file."""
        normalized_level = level.upper()
        if normalized_level not in VALID_LOG_LEVELS:
            raise ValueError(f"Unsupported log level '{level}'.")

        now = utc_now_iso()
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO activity_logs (task_id, level, component, message, created_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                (task_id, normalized_level, component, message, now),
            )
            log_id = cursor.lastrowid
            row = conn.execute(
                "SELECT * FROM activity_logs WHERE id = ?;", (log_id,)
            ).fetchone()

        file_msg = f"[{component}]" + (f" [task #{task_id}]" if task_id is not None else "") + f" {message}"
        log_method = getattr(self._file_logger, normalized_level.lower(), self._file_logger.info)
        log_method(file_msg)

        return {
            "id": row["id"],
            "task_id": row["task_id"],
            "level": row["level"],
            "component": row["component"],
            "message": row["message"],
            "created_at": row["created_at"],
        }

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a new task, link a source record, and record an activity log entry."""
        auth_status = payload.get("authorization_status", "unverified") if isinstance(payload, dict) else "unverified"
        license_note = payload.get("license_or_permission_note", "") if isinstance(payload, dict) else ""
        validate_now = bool(payload.get("validate_source", False)) if isinstance(payload, dict) else False
        copy_to_incoming = bool(payload.get("copy_to_incoming", False)) if isinstance(payload, dict) else False

        try:
            self.source_validator._validate_auth_inputs(auth_status, license_note)
            task = self.queue.create_task(payload)
        except (TaskValidationError, SourceValidationError) as exc:
            self.log_event("WARNING", "TaskQueue", f"Task creation rejected: {exc}")
            raise

        self.log_event(
            "INFO",
            "Manager",
            f"Created task #{task['id']} ({task['niche']}, {task['requested_shorts']} Shorts, source={task['source_type']}).",
            task_id=task["id"],
        )

        if validate_now:
            source_record = self.source_validator.validate_source(
                source_type=task["source_type"],
                source_value=task["source_input"],
                task_id=task["id"],
                authorization_status=auth_status,
                license_or_permission_note=license_note,
                copy_to_incoming=copy_to_incoming,
            )
            level = "INFO" if source_record["validation_status"] in ("valid", "pending") else "WARNING"
            self.log_event(
                level,
                "MediaInput",
                f"Source #{source_record['id']} validation status='{source_record['validation_status']}', auth='{source_record['authorization_status']}'.",
                task_id=task["id"],
            )
        else:
            self.source_validator.create_pending_record(
                task_id=task["id"],
                source_type=task["source_type"],
                source_value=task["source_input"],
                authorization_status=auth_status,
                license_or_permission_note=license_note,
            )

        if isinstance(payload, dict) and payload.get("autopilot"):
            self.start_task_autopilot(
                task["id"],
                whisper_model=payload.get("whisper_model"),
                captions_enabled=bool(payload.get("captions_enabled", True)),
                sync=bool(payload.get("sync", False)),
            )

        return task

    def perform_task_action(self, task_id: int, action: str) -> dict[str, Any]:
        """Execute a lifecycle action on a task and record an activity log entry."""
        try:
            task = self.queue.transition_task(task_id, action)
        except (TaskNotFoundError, TaskTransitionError, TaskValidationError) as exc:
            tid = task_id if not isinstance(exc, TaskNotFoundError) else None
            self.log_event(
                "WARNING",
                "TaskQueue",
                f"Task action '{action}' failed for #{task_id}: {exc}",
                task_id=tid,
            )
            raise

        self.log_event(
            "INFO",
            "Manager",
            f"Task #{task_id} action '{action}' succeeded; status is now '{task['status']}'.",
            task_id=task_id,
        )
        return task

    def list_tasks(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List tasks from the queue."""
        return self.queue.list_tasks(status=status, limit=limit)

    def get_task_with_logs(self, task_id: int) -> dict[str, Any]:
        """Return a task along with its associated activity logs and source record."""
        task = self.queue.get_task(task_id)
        logs = self.list_logs(task_id=task_id, limit=100)
        source = self.source_validator.get_source_for_task(task_id)
        return {"task": task, "logs": logs, "source": source}

    def validate_source(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate/inspect a standalone or task-linked media source and persist it."""
        if not isinstance(payload, dict):
            raise SourceValidationError("Request payload must be a JSON object.")

        raw_task_id = payload.get("task_id")
        task_id: int | None = None
        if raw_task_id is not None and raw_task_id != "":
            if isinstance(raw_task_id, bool):
                raise SourceValidationError("task_id must be an integer.")
            try:
                task_id = int(raw_task_id)
            except (TypeError, ValueError) as exc:
                raise SourceValidationError("task_id must be an integer.") from exc
            self.queue.get_task(task_id)

        try:
            record = self.source_validator.validate_source(
                source_type=str(payload.get("source_type") or ""),
                source_value=str(payload.get("source_value") or ""),
                task_id=task_id,
                authorization_status=str(payload.get("authorization_status") or "unverified"),
                license_or_permission_note=str(payload.get("license_or_permission_note") or ""),
                copy_to_incoming=bool(payload.get("copy_to_incoming", False)),
                check_reachability=bool(payload.get("check_reachability", True)),
            )
        except SourceValidationError as exc:
            self.log_event("WARNING", "MediaInput", f"Source validation rejected: {exc}", task_id=task_id)
            raise

        level = "INFO" if record["validation_status"] in ("valid", "pending") else "WARNING"
        detail = record["validation_error"] or f"validation='{record['validation_status']}'"
        self.log_event(
            level,
            "MediaInput",
            f"Inspected source #{record['id']} ({record['source_type']}): {detail}; auth='{record['authorization_status']}'.",
            task_id=task_id,
        )
        return record

    def validate_task_source(self, task_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run Phase 2 source validation/FFprobe inspection for an existing task."""
        task = self.queue.get_task(task_id)
        existing = self.source_validator.get_source_for_task(task_id)
        opts = payload if isinstance(payload, dict) else {}

        auth_status = str(
            opts.get("authorization_status")
            or (existing["authorization_status"] if existing else "unverified")
        )
        license_note = str(
            opts.get("license_or_permission_note")
            if "license_or_permission_note" in opts
            else (existing["license_or_permission_note"] if existing else "")
        )
        copy_to_incoming = bool(opts.get("copy_to_incoming", False))
        check_reachability = bool(opts.get("check_reachability", True))

        record = self.source_validator.validate_source(
            source_type=task["source_type"],
            source_value=task["source_input"],
            task_id=task_id,
            authorization_status=auth_status,
            license_or_permission_note=license_note,
            copy_to_incoming=copy_to_incoming,
            check_reachability=check_reachability,
            existing_record_id=existing["id"] if existing else None,
        )
        level = "INFO" if record["validation_status"] in ("valid", "pending") else "WARNING"
        self.log_event(
            level,
            "MediaInput",
            f"Validated source #{record['id']} for task #{task_id}: {record['validation_status']} (auth={record['authorization_status']}).",
            task_id=task_id,
        )
        return record

    def update_source_authorization(
        self, source_id: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Update authorization status and permission note for a source record."""
        if not isinstance(payload, dict):
            raise SourceValidationError("Request payload must be a JSON object.")
        auth_status = payload.get("authorization_status")
        note = payload.get("license_or_permission_note", "")
        if not isinstance(auth_status, str):
            raise SourceValidationError("authorization_status is required.")
        if not isinstance(note, str):
            raise SourceValidationError("license_or_permission_note must be a string.")

        record = self.source_validator.update_authorization(source_id, auth_status, note)
        self.log_event(
            "INFO",
            "MediaInput",
            f"Updated source #{source_id} authorization to '{record['authorization_status']}'.",
            task_id=record["task_id"],
        )
        return record

    def list_sources(
        self,
        *,
        task_id: int | None = None,
        authorization_status: str | None = None,
        validation_status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Return persisted source records and actual incoming media files."""
        sources = self.source_validator.list_sources(
            task_id=task_id,
            authorization_status=authorization_status,
            validation_status=validation_status,
            limit=limit,
        )
        incoming_files = self.source_validator.list_incoming_files()
        return {"sources": sources, "incoming_files": incoming_files}

    def get_source(self, source_id: int) -> dict[str, Any]:
        """Return a single source record by ID."""
        return self.source_validator.get_source(source_id)

    def start_task_analysis(
        self,
        task_id: int,
        model_name: str | None = None,
        sync: bool = False,
    ) -> dict[str, Any]:
        """Start sequential Phase 3 Whisper video analysis for a validated, authorized task."""
        task = self.queue.get_task(task_id)
        source = self.source_validator.get_source_for_task(task_id)
        self.ai_client.unload_model()

        if (
            source is not None
            and source["source_type"] == "url"
            and source["authorization_status"] == "authorized"
            and not source.get("imported_path")
        ):
            self.autopilot._retrieve_and_inspect(task)
            source = self.source_validator.get_source_for_task(task_id)

        try:
            analysis_id, media_path, chosen_model = self.analyzer.prepare_run(
                task, source, model_name=model_name
            )
        except (AnalysisValidationError, AnalysisConflictError) as exc:
            self.log_event("WARNING", "Analyzer", f"Analysis rejected for task #{task_id}: {exc}", task_id=task_id)
            raise

        def _worker() -> None:
            try:
                self.analyzer.execute_prepared_run(
                    analysis_id=analysis_id,
                    task=task,
                    media_path=media_path,
                    model_name=chosen_model,
                    log_cb=self.log_event,
                )
            except Exception:
                # Error is already logged and recorded in SQLite by execute_prepared_run
                pass

        if sync:
            result = self.analyzer.execute_prepared_run(
                analysis_id=analysis_id,
                task=task,
                media_path=media_path,
                model_name=chosen_model,
                log_cb=self.log_event,
            )
            return {"mode": "sync", **result}

        self._analysis_threads = [t for t in self._analysis_threads if t.is_alive()]
        thread = threading.Thread(target=_worker, name=f"analyzer-task-{task_id}", daemon=True)
        self._analysis_threads.append(thread)
        thread.start()
        return {
            "mode": "async",
            "analysis_id": analysis_id,
            "task_id": task_id,
            "model_name": chosen_model,
            "status": "running",
        }

    def get_task_analysis(self, task_id: int) -> dict[str, Any]:
        """Return task metadata plus its latest analysis run and candidate moments."""
        task = self.queue.get_task(task_id)
        return {"task": task, **self.analyzer.get_task_analysis(task_id)}

    def set_moment_selected(self, moment_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Toggle or set selected_flag for a candidate Shorts moment."""
        if not isinstance(payload, dict) or not isinstance(payload.get("selected"), bool):
            raise AnalysisValidationError("Payload must include boolean 'selected'.")
        moment = self.analyzer.set_moment_selected(moment_id, payload["selected"])
        self.log_event(
            "INFO",
            "Analyzer",
            f"Candidate moment #{moment_id} marked selected={moment['selected_flag']}.",
            task_id=moment["task_id"],
        )
        return moment

    def start_task_clipping(
        self,
        task_id: int,
        *,
        moment_id: int | None = None,
        captions_enabled: bool = True,
        sync: bool = False,
    ) -> dict[str, Any]:
        """Start sequential Phase 4 9:16 vertical Short rendering for a task's selected moments."""
        task = self.queue.get_task(task_id)
        source = self.source_validator.get_source_for_task(task_id)
        analysis_data = self.analyzer.get_task_analysis(task_id)
        self.ai_client.unload_model()
        try:
            media_path, has_audio, target_moments, clip_ids, segments = self.clipper.prepare_job(
                task=task,
                source=source,
                analysis=analysis_data.get("analysis"),
                moments=analysis_data.get("moments") or [],
                moment_id=moment_id,
                captions_enabled=captions_enabled,
            )
        except (ClipValidationError, ClipConflictError, ClipNotFoundError) as exc:
            self.log_event("WARNING", "Clipper", f"Clip job rejected for task #{task_id}: {exc}", task_id=task_id)
            raise

        def _worker() -> None:
            try:
                self.clipper.execute_prepared_job(
                    task=task,
                    media_path=media_path,
                    has_audio=has_audio,
                    moments=target_moments,
                    clip_ids=clip_ids,
                    segments=segments,
                    captions_enabled=captions_enabled,
                    log_cb=self.log_event,
                )
            except Exception:
                pass

        if sync:
            clips = self.clipper.execute_prepared_job(
                task=task,
                media_path=media_path,
                has_audio=has_audio,
                moments=target_moments,
                clip_ids=clip_ids,
                segments=segments,
                captions_enabled=captions_enabled,
                log_cb=self.log_event,
            )
            return {"mode": "sync", "task_id": task_id, "clips": clips}

        self._clip_threads = [t for t in self._clip_threads if t.is_alive()]
        thread = threading.Thread(target=_worker, name=f"clipper-task-{task_id}", daemon=True)
        self._clip_threads.append(thread)
        thread.start()
        return {
            "mode": "async",
            "task_id": task_id,
            "clip_ids": clip_ids,
            "status": "rendering",
        }

    def list_task_clips(self, task_id: int) -> dict[str, Any]:
        """Return task details and all exported clips for that task."""
        task = self.queue.get_task(task_id)
        return {"task": task, "clips": self.clipper.list_clips_for_task(task_id)}

    def list_exports(self, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Return exported clips across all tasks."""
        clips = self.clipper.list_all_clips(status=status, limit=limit)
        return {"clips": clips}

    def get_ai_status(self) -> dict[str, Any]:
        """Return local Ollama reachability and model availability."""
        return self.ai_client.check_status()

    def ai_rank_task_moments(
        self, task_id: int, apply_selection: bool = True
    ) -> dict[str, Any]:
        """Re-rank a task's candidate moments using local Ollama."""
        task = self.queue.get_task(task_id)
        analysis_data = self.analyzer.get_task_analysis(task_id)
        try:
            moments = self.metadata_agent.rank_task_moments(
                task=task,
                analysis=analysis_data.get("analysis"),
                moments=analysis_data.get("moments") or [],
                apply_selection=apply_selection,
            )
        except (MetadataValidationError, MetadataConflictError, OllamaError, OllamaResponseError) as exc:
            self.log_event("WARNING", "MetadataAgent", f"AI ranking failed for task #{task_id}: {exc}", task_id=task_id)
            raise

        self.log_event(
            "INFO",
            "MetadataAgent",
            f"AI re-ranked {len(moments)} candidate moment(s) for task #{task_id} using {self.ai_client.model}.",
            task_id=task_id,
        )
        return {"task_id": task_id, "model_used": self.ai_client.model, "moments": moments}

    def generate_clip_metadata(self, clip_id: int) -> dict[str, Any]:
        """Generate grounded Shorts metadata for an exported clip via Ollama."""
        try:
            metadata = self.metadata_agent.generate_clip_metadata(clip_id)
        except (MetadataNotFoundError, MetadataConflictError, OllamaError, OllamaResponseError) as exc:
            self.log_event("WARNING", "MetadataAgent", f"Metadata generation failed for clip #{clip_id}: {exc}")
            raise

        self.log_event(
            "INFO",
            "MetadataAgent",
            f"Generated metadata for clip #{clip_id} using {metadata['model_used']}.",
            task_id=metadata["task_id"],
        )
        return metadata

    def get_clip_metadata(self, clip_id: int) -> dict[str, Any]:
        """Return an exported clip and its metadata."""
        return self.metadata_agent.get_clip_metadata(clip_id)

    def update_clip_metadata(self, clip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Save owner-edited metadata for an exported clip."""
        metadata = self.metadata_agent.update_clip_metadata(clip_id, payload)
        self.log_event(
            "INFO",
            "MetadataAgent",
            f"Owner updated metadata for clip #{clip_id}.",
            task_id=metadata["task_id"],
        )
        return metadata

    def get_youtube_status(self) -> dict[str, Any]:
        """Return safe YouTube OAuth connection status."""
        return self.youtube_client.get_status()

    def connect_youtube(self) -> dict[str, Any]:
        """Run local OAuth flow to connect the owner's YouTube channel."""
        status = self.youtube_client.connect()
        self.log_event(
            "INFO",
            "YouTube",
            f"Connected YouTube channel: {status.get('channel_title') or 'Authenticated'}.",
        )
        return status

    def disconnect_youtube(self) -> dict[str, Any]:
        """Remove local YouTube OAuth token."""
        status = self.youtube_client.disconnect()
        self.log_event("INFO", "YouTube", "Disconnected local YouTube OAuth token.")
        return status

    def list_publishing(self) -> dict[str, Any]:
        """Return YouTube status and all completed clips with approval/upload state."""
        return {
            "youtube": self.get_youtube_status(),
            "items": self.publisher.list_publishing_items(),
        }

    def approve_clip(self, clip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Explicitly approve a completed Short for YouTube publishing."""
        if not isinstance(payload, dict):
            raise PublishValidationError("Request payload must be a JSON object.")
        upload = self.publisher.approve_clip(
            clip_id,
            privacy_status=str(payload.get("privacy_status") or "private"),
            scheduled_publish_at=payload.get("scheduled_publish_at"),
            owner_note=str(payload.get("owner_note") or ""),
        )
        self.log_event(
            "INFO",
            "Publisher",
            f"Owner approved clip #{clip_id} (privacy={upload['privacy_status']}).",
            task_id=upload["task_id"],
        )
        return upload

    def reject_clip(self, clip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Explicitly reject a completed Short from publishing."""
        if not isinstance(payload, dict):
            raise PublishValidationError("Request payload must be a JSON object.")
        upload = self.publisher.reject_clip(
            clip_id, owner_note=str(payload.get("owner_note") or "")
        )
        self.log_event(
            "INFO",
            "Publisher",
            f"Owner rejected clip #{clip_id} from publishing.",
            task_id=upload["task_id"],
        )
        return upload

    def publish_clip(self, clip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Upload an approved Short to YouTube after passing all safety gates."""
        force = bool(payload.get("force", False)) if isinstance(payload, dict) else False
        try:
            upload = self.publisher.publish_clip(clip_id, force=force)
        except (PublishValidationError, PublishConflictError, YouTubeError) as exc:
            self.log_event("WARNING", "Publisher", f"Publish blocked/failed for clip #{clip_id}: {exc}")
            raise

        self.log_event(
            "INFO",
            "Publisher",
            f"Uploaded clip #{clip_id} to YouTube (video_id={upload['youtube_video_id']}).",
            task_id=upload["task_id"],
        )
        return upload

    def list_approved_creators(self) -> list[dict[str, Any]]:
        return self.research_agent.list_creators()

    def add_approved_creator(self, payload: dict[str, Any]) -> dict[str, Any]:
        creator = self.research_agent.add_creator(payload)
        self.log_event(
            "INFO",
            "Research",
            f"Added approved creator #{creator['id']}: {creator['channel_or_creator_name']} ({creator['platform']}).",
        )
        return creator

    def delete_approved_creator(self, creator_id: int) -> None:
        self.research_agent.delete_creator(creator_id)
        self.log_event("INFO", "Research", f"Removed approved creator #{creator_id}.")

    def search_discovery(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise DiscoveryValidationError("Request payload must be a JSON object.")
        result = self.research_agent.search_permitted_content(
            query=str(payload.get("query") or ""),
            niche=str(payload.get("niche") or ""),
            max_results=int(payload.get("max_results", 10)),
            providers=payload.get("providers"),
        )
        self.log_event(
            "INFO",
            "Research",
            f"Discovery search '{payload.get('query')}' inserted {result['inserted_count']} new candidate(s).",
        )
        return result

    def list_discovery_results(
        self, review_status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        return self.research_agent.list_results(review_status=review_status, limit=limit)

    def dismiss_discovery_result(self, discovery_id: int) -> dict[str, Any]:
        res = self.research_agent.dismiss_result(discovery_id)
        self.log_event("INFO", "Research", f"Dismissed discovery result #{discovery_id}.")
        return res

    def promote_discovery_result(
        self, discovery_id: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        opts = payload if isinstance(payload, dict) else {}
        req_shorts = int(opts.get("requested_shorts", 3))
        download_now = bool(opts.get("download_now", False))
        res = self.research_agent.promote_discovery_to_task(
            discovery_id,
            requested_shorts=req_shorts,
            download_now=download_now,
        )
        self.log_event(
            "INFO",
            "Research",
            f"Promoted discovery #{discovery_id} to task #{res['task']['id']} (download_now={download_now}).",
            task_id=res["task"]["id"],
        )
        return res

    def get_analytics(self) -> dict[str, Any]:
        """Return real pipeline analytics, YouTube snapshots, and recommendations."""
        return self.analytics_agent.build_analytics_summary()

    def sync_analytics(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Sync live YouTube statistics for uploaded clips."""
        clip_id = None
        if isinstance(payload, dict) and payload.get("clip_id") is not None:
            clip_id = int(payload["clip_id"])
        res = self.analytics_agent.sync_youtube_analytics(clip_id=clip_id)
        self.log_event("INFO", "Analytics", res["note"])
        return res

    def generate_optimization_insights(self) -> dict[str, Any]:
        """Recompute and persist data-grounded optimization recommendations."""
        recs = self.analytics_agent.generate_optimization_insights()
        self.log_event(
            "INFO",
            "Analytics",
            f"Generated {len(recs)} optimization recommendation(s).",
        )
        return {"recommendations": recs}

    def start_task_autopilot(
        self,
        task_id: int,
        *,
        whisper_model: str | None = None,
        captions_enabled: bool = True,
        sync: bool = False,
    ) -> dict[str, Any]:
        """Run the unified Link-to-Short Autopilot pipeline for a task."""
        self.queue.get_task(task_id)
        return self.autopilot.start(
            task_id,
            whisper_model=whisper_model,
            captions_enabled=captions_enabled,
            sync=sync,
        )

    def sync_agency_state(self) -> dict[str, Any]:
        """Synchronize completed clips into metadata & approval queue, clean temp files, and refresh insights."""
        with self.db.connect() as conn:
            completed_clips = conn.execute(
                "SELECT id, task_id FROM exported_clips WHERE status = 'completed' ORDER BY id ASC;"
            ).fetchall()

        metadata_backfilled = 0
        uploads_queued = 0

        for row in completed_clips:
            clip_id = int(row["id"])
            task_id = int(row["task_id"])
            with self.db.connect() as conn:
                has_meta = conn.execute(
                    "SELECT 1 FROM clip_metadata WHERE exported_clip_id = ?;", (clip_id,)
                ).fetchone()
                has_upload = conn.execute(
                    "SELECT 1 FROM youtube_uploads WHERE exported_clip_id = ?;", (clip_id,)
                ).fetchone()

            if has_meta is None:
                self.autopilot._fallback_metadata(clip_id)
                metadata_backfilled += 1
            if has_upload is None:
                self.publisher._get_or_create_upload_row(clip_id, task_id)
                uploads_queued += 1

        temp_cleaned = 0
        if self._processing_lock.acquire(blocking=False):
            try:
                proc_dir = Path(self.settings["storage"]["media_processing"])
                if proc_dir.exists():
                    for entry in proc_dir.iterdir():
                        try:
                            if entry.is_dir():
                                shutil.rmtree(entry, ignore_errors=True)
                            else:
                                entry.unlink(missing_ok=True)
                            temp_cleaned += 1
                        except OSError:
                            pass
            finally:
                self._processing_lock.release()

        recs = self.analytics_agent.generate_optimization_insights()
        sched_res = self.publisher.run_scheduled_uploads()
        summary = {
            "completed_clips_checked": len(completed_clips),
            "metadata_backfilled": metadata_backfilled,
            "uploads_queued": uploads_queued,
            "temp_cleaned": temp_cleaned,
            "recommendations_count": len(recs),
            "scheduled_uploaded": sched_res.get("uploaded", 0),
        }
        self.log_event(
            "INFO",
            "Sync",
            f"Agency state synced: {summary['completed_clips_checked']} clips checked, {metadata_backfilled} metadata backfilled, {uploads_queued} queued for approval, {temp_cleaned} temp items cleaned, {summary['scheduled_uploaded']} scheduled uploaded.",
        )
        return summary

    def run_scheduler(self, now_iso: str | None = None) -> dict[str, Any]:
        """Check approved scheduled uploads and publish any whose target time is due."""
        res = self.publisher.run_scheduled_uploads(now_iso=now_iso)
        self.log_event("INFO", "Scheduler", res["note"])
        return res

    def send_approval_email(self, upload_id: int) -> dict[str, Any]:
        """Generate outbox preview and send approval email for a youtube_uploads row."""
        with self.db.connect() as conn:
            up_row = conn.execute(
                "SELECT * FROM youtube_uploads WHERE id = ?;", (int(upload_id),)
            ).fetchone()
            if up_row is None:
                raise PublishNotFoundError(f"Upload record #{upload_id} was not found.")
            clip_id = int(up_row["exported_clip_id"])
            meta_row = conn.execute(
                "SELECT title, description FROM clip_metadata WHERE exported_clip_id = ?;",
                (clip_id,),
            ).fetchone()
            task_row = conn.execute(
                "SELECT title FROM tasks WHERE id = ?;", (up_row["task_id"],)
            ).fetchone()

        title = (
            str(meta_row["title"])
            if meta_row and meta_row["title"]
            else (str(task_row["title"]) if task_row else f"Short #{clip_id}")
        )
        description = str(meta_row["description"]) if meta_row and meta_row["description"] else ""
        res = self.email_notifier.send_approval_email(
            upload_id=int(up_row["id"]),
            clip_id=clip_id,
            title=title,
            description=description,
            scheduled_publish_at=up_row["scheduled_publish_at"],
            approve_token=str(up_row["approve_token"] or ""),
            reject_token=str(up_row["reject_token"] or ""),
        )
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE youtube_uploads SET email_sent_at = ?, updated_at = ? WHERE id = ?;",
                (now, now, int(up_row["id"])),
            )
        self.log_event(
            "INFO",
            "EmailApproval",
            f"Prepared approval email for upload #{upload_id} (clip #{clip_id}, to={res['recipient']}, status={res['smtp_status']}).",
            task_id=int(up_row["task_id"]),
        )
        return res

    def get_email_settings(self) -> dict[str, Any]:
        """Return email configuration with smtp_pass masked."""
        cfg = dict(self.settings.get("email", {}))
        has_pass = bool(self.email_notifier._setting("smtp_pass", "SMTP_PASS"))
        return {
            "smtp_host": self.email_notifier._setting("smtp_host", "SMTP_HOST", "smtp.gmail.com"),
            "smtp_port": int(self.email_notifier._setting("smtp_port", "SMTP_PORT", "587")),
            "smtp_user": self.email_notifier._setting("smtp_user", "SMTP_USER"),
            "smtp_pass_configured": has_pass,
            "approval_email_to": self.email_notifier._setting("approval_email_to", "APPROVAL_EMAIL_TO"),
            "public_base_url": self.email_notifier._setting("public_base_url", "PUBLIC_BASE_URL", "http://127.0.0.1:8000"),
        }

    def update_email_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Update email settings in memory and persist to config/settings.json."""
        if not isinstance(payload, dict):
            raise ValueError("Request payload must be a JSON object.")
        email_cfg = self.settings.setdefault("email", {})
        for key in ("smtp_host", "smtp_user", "approval_email_to", "public_base_url"):
            if key in payload and isinstance(payload[key], str):
                email_cfg[key] = payload[key].strip()
        if "smtp_port" in payload and payload["smtp_port"] is not None:
            email_cfg["smtp_port"] = int(payload["smtp_port"])
        if "smtp_pass" in payload and isinstance(payload["smtp_pass"], str) and payload["smtp_pass"].strip():
            email_cfg["smtp_pass"] = payload["smtp_pass"].strip()
        self.email_notifier.cfg = dict(email_cfg)
        if DEFAULT_SETTINGS_PATH.is_file() and str(self.workspace_root) == str(PROJECT_ROOT):
            DEFAULT_SETTINGS_PATH.write_text(
                json.dumps(self.settings, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        self.log_event("INFO", "EmailApproval", "Updated email approval settings.")
        return self.get_email_settings()

    def send_test_approval_email(self) -> dict[str, Any]:
        """Send a test approval email / outbox preview."""
        res = self.email_notifier.send_test_email()
        self.log_event(
            "INFO",
            "EmailApproval",
            f"Test approval email processed (to={res['recipient']}, status={res['smtp_status']}).",
        )
        return res

    def process_approval_token(self, token: str, action: str) -> dict[str, Any]:
        """Process a one-time email approve/reject token and return confirmation details."""
        updated = self.publisher.process_approval_token(token, action)
        with self.db.connect() as conn:
            meta_row = conn.execute(
                "SELECT title FROM clip_metadata WHERE exported_clip_id = ?;",
                (updated["exported_clip_id"],),
            ).fetchone()
        title = str(meta_row["title"]) if meta_row and meta_row["title"] else f"Short #{updated['exported_clip_id']}"
        self.log_event(
            "INFO",
            "EmailApproval",
            f"Clip #{updated['exported_clip_id']} {updated['approval_status']} via email token.",
            task_id=updated["task_id"],
        )
        return {"upload": updated, "title": title}

    def list_logs(
        self,
        level: str | None = None,
        task_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query persistent activity logs ordered newest-first."""
        if limit < 1 or limit > 500:
            raise TaskValidationError("limit must be between 1 and 500.")

        clauses: list[str] = []
        params: list[Any] = []

        if level and level.upper() != "ALL":
            norm_level = level.upper()
            if norm_level not in VALID_LOG_LEVELS:
                raise TaskValidationError(f"Invalid log level filter '{level}'.")
            clauses.append("level = ?")
            params.append(norm_level)

        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(int(task_id))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        query = f"SELECT * FROM activity_logs {where_sql} ORDER BY id DESC LIMIT ?;"

        with self.db.connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()

        return [
            {
                "id": r["id"],
                "task_id": r["task_id"],
                "level": r["level"],
                "component": r["component"],
                "message": r["message"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_overview(self) -> dict[str, Any]:
        """Return real database counts and storage status for the overview page."""
        return {
            "counts": self.queue.get_overview_counts(),
            "storage": self.get_storage_status(),
            "phase": self.settings.get("phase", 1),
            "phase_name": self.settings.get("phase_name", "Foundation"),
        }

    def get_storage_status(self) -> dict[str, Any]:
        """Inspect free and total disk space for the configured workspace drive."""
        min_free_gb = float(self.settings["storage"].get("min_free_disk_gb", 5.0))
        target = self.workspace_root if self.workspace_root.exists() else self.db.db_path.parent
        try:
            usage = shutil.disk_usage(target)
            gb = 1024 ** 3
            total_gb = round(usage.total / gb, 2)
            used_gb = round(usage.used / gb, 2)
            free_gb = round(usage.free / gb, 2)
            return {
                "path": str(target),
                "available": True,
                "total_gb": total_gb,
                "used_gb": used_gb,
                "free_gb": free_gb,
                "min_free_disk_gb": min_free_gb,
                "low_disk_warning": free_gb < min_free_gb,
            }
        except OSError as exc:
            return {
                "path": str(target),
                "available": False,
                "error": str(exc),
                "min_free_disk_gb": min_free_gb,
                "low_disk_warning": False,
            }

    def get_health(self) -> dict[str, Any]:
        """Return live backend health information."""
        db_ok = self.db.health_check()
        server_cfg = self.settings.get("server", {})
        return {
            "status": "ok" if db_ok else "degraded",
            "project": self.settings.get("project_name", "YouTubeAgency"),
            "phase": self.settings.get("phase", 1),
            "phase_name": self.settings.get("phase_name", "Foundation"),
            "database": "connected" if db_ok else "error",
            "server": f"{server_cfg.get('host', '127.0.0.1')}:{server_cfg.get('port', 8000)}",
            "storage": self.get_storage_status(),
            "ai": self.ai_client.check_status(),
            "timestamp": utc_now_iso(),
        }

    def get_public_settings(self) -> dict[str, Any]:
        """Return safe local configuration plus explicit phase capability status."""
        safe_settings = copy.deepcopy(self.settings)
        if isinstance(safe_settings.get("email"), dict):
            safe_settings["email"]["smtp_pass_configured"] = bool(
                safe_settings["email"].get("smtp_pass")
            )
            safe_settings["email"]["smtp_pass"] = ""
        return {
            "settings": safe_settings,
            "storage_status": self.get_storage_status(),
            "phases": [
                {"phase": 1, "name": "Foundation", "status": "implemented"},
                {"phase": 2, "name": "Video Input & Source Validation", "status": "implemented"},
                {"phase": 3, "name": "Video Analysis (Whisper)", "status": "implemented"},
                {"phase": 4, "name": "Automatic Clipping (FFmpeg)", "status": "implemented"},
                {"phase": 5, "name": "AI Content Intelligence (Ollama)", "status": "implemented"},
                {"phase": 6, "name": "YouTube Publishing (OAuth)", "status": "implemented"},
                {"phase": 7, "name": "Content Discovery", "status": "implemented"},
                {"phase": 8, "name": "Analytics & Optimization", "status": "implemented"},
            ],
        }
