"""Unified One-Click Link-to-Short Autopilot pipeline orchestrator."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any, Callable

from engine.db import utc_now_iso
from engine.media_input import inspect_video_ffprobe

YTDLP_SAFE_FORMAT = (
    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]"
    "/best[height<=1080][ext=mp4]/best"
)


class AutopilotValidationError(ValueError):
    """Raised when autopilot preconditions fail."""


class AutopilotConflictError(RuntimeError):
    """Raised when an autopilot pipeline is already running."""


def download_url_ytdlp(url: str, dest_dir: Path, timeout: int = 300) -> Path:
    """Download a permitted video URL into media/incoming with a 1080p MP4 cap."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(dest_dir / "autopilot_%(id)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "-f",
        YTDLP_SAFE_FORMAT,
        "--merge-output-format",
        "mp4",
        "-o",
        out_tmpl,
        "--print",
        "after_move:filepath",
        url,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
        raise RuntimeError(f"yt-dlp download failed: {tail[0]}")
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines or not Path(lines[-1]).is_file():
        raise RuntimeError("yt-dlp did not produce an output video file.")
    return Path(lines[-1])


class AutopilotPipeline:
    """Sequentially chains Download/Validate -> Whisper -> AI Rank -> 9:16 Render -> Metadata -> Approval Queue."""

    def __init__(
        self,
        manager: Any,
        download_fn: Callable[[str, Path], Path] | None = None,
    ) -> None:
        self.manager = manager
        self._download_fn = download_fn
        self._autopilot_lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    def _set_stage(self, task_id: int, stage: str, progress: int, message: str) -> None:
        with self.manager.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'processing', progress = ?, updated_at = ? WHERE id = ?;",
                (progress, utc_now_iso(), task_id),
            )
        self.manager.log_event("INFO", "Autopilot", f"[{stage}] {message}", task_id=task_id)

    def _retrieve_and_inspect(self, task: dict[str, Any]) -> None:
        task_id = task["id"]
        source = self.manager.source_validator.get_source_for_task(task_id)
        if source is None:
            raise AutopilotValidationError("Task has no linked source record.")
        if source["authorization_status"] != "authorized":
            raise AutopilotValidationError(
                f"Source authorization_status is '{source['authorization_status']}'; explicit owner authorization is required before Autopilot."
            )

        if source["source_type"] == "url" and not source.get("imported_path"):
            self._set_stage(task_id, "downloading", 15, f"Retrieving permitted URL: {source['source_value']}")
            incoming_dir = Path(self.manager.settings["storage"]["media_incoming"])
            incoming_dir.mkdir(parents=True, exist_ok=True)
            min_free = float(self.manager.settings["storage"].get("min_free_disk_gb", 5.0))
            free_gb = shutil.disk_usage(incoming_dir).free / (1024 ** 3)
            if free_gb < min_free:
                raise AutopilotValidationError(
                    f"Insufficient free disk space ({free_gb:.2f} GB free; minimum {min_free:.2f} GB required)."
                )
            if self._download_fn is not None:
                downloaded = self._download_fn(source["source_value"], incoming_dir)
            else:
                downloaded = download_url_ytdlp(source["source_value"], incoming_dir)

            meta = inspect_video_ffprobe(
                downloaded,
                ffprobe_bin=str(self.manager.settings.get("ffmpeg", {}).get("ffprobe_bin", "ffprobe")),
                timeout=20,
            )
            now = utc_now_iso()
            with self.manager.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE source_records
                    SET source_type = 'local_file',
                        source_value = ?,
                        imported_path = ?,
                        media_metadata_json = ?,
                        validation_status = 'valid',
                        validation_error = NULL,
                        verified_at = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        str(downloaded),
                        str(downloaded),
                        json.dumps(meta, ensure_ascii=False),
                        now,
                        now,
                        source["id"],
                    ),
                )
        elif source["validation_status"] != "valid":
            self._set_stage(task_id, "downloading", 15, "Validating local video file with FFprobe.")
            res = self.manager.validate_task_source(task_id, {})
            if res["validation_status"] != "valid":
                raise AutopilotValidationError(
                    res.get("validation_error") or "Source validation failed."
                )

    def run_sync(
        self,
        task_id: int,
        *,
        whisper_model: str | None = None,
        captions_enabled: bool = True,
    ) -> dict[str, Any]:
        """Execute the full Link-to-Short Autopilot pipeline synchronously."""
        task = self.manager.queue.get_task(task_id)
        if task["status"] == "cancelled":
            raise AutopilotValidationError("Cannot run Autopilot on a cancelled task.")

        try:
            # Stage 1: Retrieve & Inspect
            self._retrieve_and_inspect(task)

            # Stage 2: Transcribe & Detect Hook Moments
            self._set_stage(task_id, "analyzing", 35, "Running local Whisper transcription & hook detection.")
            self.manager.start_task_analysis(task_id, model_name=whisper_model, sync=True)

            # Stage 3: AI Hook Ranking (Ollama) with deterministic fallback
            ai_status = self.manager.get_ai_status()
            if ai_status.get("reachable") and ai_status.get("model_available"):
                self._set_stage(task_id, "ai_ranking", 60, "Ranking candidate hook moments with Ollama.")
                try:
                    self.manager.ai_rank_task_moments(task_id, apply_selection=True)
                except Exception as exc:
                    self.manager.log_event(
                        "WARNING",
                        "Autopilot",
                        f"[ai_ranking] Ollama ranking skipped ({exc}); using Phase 3 hook scores.",
                        task_id=task_id,
                    )
                finally:
                    self.manager.ai_client.unload_model()
            else:
                self.manager.log_event(
                    "INFO",
                    "Autopilot",
                    "[ai_ranking] Ollama unavailable; using Phase 3 deterministic hook ranking.",
                    task_id=task_id,
                )

            # Stage 4: Vertical 9:16 Rendering & Dynamic Captions
            self._set_stage(task_id, "rendering", 75, "Rendering 1080x1920 vertical Shorts with captions.")
            clip_res = self.manager.start_task_clipping(
                task_id, captions_enabled=captions_enabled, sync=True
            )
            clips = clip_res.get("clips") or []

            # Stage 5: YouTube Shorts Metadata & Queue for Owner Approval
            self._set_stage(task_id, "generating_metadata", 92, "Generating Shorts metadata & queueing for approval.")
            ai_ready = ai_status.get("reachable") and ai_status.get("model_available")
            for c in clips:
                if c["status"] != "completed":
                    continue
                if ai_ready:
                    try:
                        self.manager.generate_clip_metadata(c["id"])
                    except Exception:
                        self._fallback_metadata(c["id"])
                else:
                    self._fallback_metadata(c["id"])
                up_row = self.manager.publisher._get_or_create_upload_row(c["id"], task_id)
                try:
                    self.manager.send_approval_email(up_row["id"])
                except Exception:
                    pass

            if ai_ready:
                self.manager.ai_client.unload_model()

            now = utc_now_iso()
            with self.manager.db.connect() as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'completed', progress = 100, error_message = NULL, updated_at = ? WHERE id = ?;",
                    (now, task_id),
                )
            self.manager.log_event(
                "INFO",
                "Autopilot",
                f"[ready_for_approval] Autopilot finished: {len(clips)} Short(s) ready in Publishing Center.",
                task_id=task_id,
            )
            return {"task_id": task_id, "status": "completed", "clips": clips}

        except Exception as exc:
            err_msg = str(exc)
            with self.manager.db.connect() as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'failed', error_message = ?, updated_at = ? WHERE id = ?;",
                    (err_msg, utc_now_iso(), task_id),
                )
            self.manager.log_event(
                "ERROR", "Autopilot", f"Autopilot failed for task #{task_id}: {err_msg}", task_id=task_id
            )
            raise

    def _fallback_metadata(self, clip_id: int) -> None:
        _, task_row, moment_row = self.manager.metadata_agent._get_clip_and_context(clip_id)
        excerpt = " ".join(str(moment_row["excerpt"]).split())
        title = (excerpt[:67].rsplit(" ", 1)[0] + "...") if len(excerpt) > 70 else excerpt
        if not title:
            title = str(task_row["title"])[:70]
        self.manager.metadata_agent.update_clip_metadata(
            clip_id,
            {
                "title": title[:70],
                "description": excerpt[:400] or str(task_row["instruction"]),
                "hashtags": ["#Shorts"],
                "keywords": [str(task_row["niche"])],
                "suggested_category": "Entertainment",
                "pinned_comment": "What do you think?",
            },
        )

    def start(
        self,
        task_id: int,
        *,
        whisper_model: str | None = None,
        captions_enabled: bool = True,
        sync: bool = False,
    ) -> dict[str, Any]:
        """Start Autopilot synchronously or in a background worker thread."""
        if not self._autopilot_lock.acquire(blocking=False):
            raise AutopilotConflictError("An Autopilot pipeline is already running.")

        if sync:
            try:
                return {"mode": "sync", **self.run_sync(task_id, whisper_model=whisper_model, captions_enabled=captions_enabled)}
            finally:
                self._autopilot_lock.release()

        def _worker() -> None:
            try:
                self.run_sync(task_id, whisper_model=whisper_model, captions_enabled=captions_enabled)
            except Exception:
                pass
            finally:
                self._autopilot_lock.release()

        self._threads = [t for t in self._threads if t.is_alive()]
        thread = threading.Thread(target=_worker, name=f"autopilot-task-{task_id}", daemon=True)
        self._threads.append(thread)
        thread.start()
        return {"mode": "async", "task_id": task_id, "status": "processing"}

    def join_all(self, timeout: float = 15.0) -> None:
        for t in list(self._threads):
            if t.is_alive():
                t.join(timeout=timeout)
