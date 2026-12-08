"""Phase 4 Automatic Clipping agent: SRT generation, 9:16 FFmpeg rendering, and thumbnails."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import textwrap
import threading
from typing import Any, Callable

from engine.db import Database, utc_now_iso
from engine.media_input import inspect_video_ffprobe


class ClipValidationError(ValueError):
    """Raised when clip generation preconditions or inputs fail validation."""


class ClipConflictError(RuntimeError):
    """Raised when another heavy processing job is already active."""


class ClipNotFoundError(LookupError):
    """Raised when a requested clip or moment is not found."""


def format_srt_timestamp(seconds: float) -> str:
    """Format a non-negative seconds float as SRT 'HH:MM:SS,mmm'."""
    total_ms = int(round(max(0.0, float(seconds)) * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _chunk_words_for_shorts(text: str, max_chars: int = 24, max_words: int = 4) -> list[str]:
    """Split a transcript segment into short, punchy 2-4 word Shorts caption chunks."""
    words = text.split()
    if not words:
        return []
    chunks: list[str] = []
    current: list[str] = []
    for w in words:
        candidate = " ".join(current + [w])
        if current and (len(current) >= max_words or len(candidate) > max_chars):
            chunks.append(" ".join(current))
            current = [w]
        else:
            current.append(w)
    if current:
        chunks.append(" ".join(current))
    return chunks


def build_srt_for_moment(
    segments: list[dict[str, Any]],
    clip_start: float,
    clip_end: float,
    wrap_width: int = 24,
) -> str:
    """Build an SRT subtitle string with punchy Shorts chunks shifted relative to clip_start."""
    if clip_end <= clip_start:
        return ""

    clip_dur = clip_end - clip_start
    blocks: list[str] = []
    cue_idx = 1

    for seg in segments or []:
        seg_start = float(seg.get("start", 0.0))
        seg_end = float(seg.get("end", 0.0))
        text = " ".join(str(seg.get("text") or "").split())
        if not text or seg_end <= clip_start or seg_start >= clip_end:
            continue

        rel_start = max(0.0, seg_start - clip_start)
        rel_end = min(clip_dur, seg_end - clip_start)
        span = rel_end - rel_start
        if span < 0.05:
            continue

        chunks = _chunk_words_for_shorts(text, max_chars=wrap_width, max_words=4)
        total_chars = sum(len(c) for c in chunks) or 1
        cursor = rel_start
        for idx, chunk in enumerate(chunks):
            if idx == len(chunks) - 1:
                c_end = rel_end
            else:
                c_dur = span * (len(chunk) / total_chars)
                c_end = min(rel_end, cursor + max(0.15, c_dur))
            if (c_end - cursor) < 0.05:
                continue
            blocks.append(
                f"{cue_idx}\n"
                f"{format_srt_timestamp(cursor)} --> {format_srt_timestamp(c_end)}\n"
                f"{chunk}"
            )
            cue_idx += 1
            cursor = c_end

    return ("\n\n".join(blocks) + "\n") if blocks else ""


def _sanitize_slug(text: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return (slug[:max_len].strip("_") or "short")


def _row_to_clip_dict(row: Any) -> dict[str, Any]:
    out_path = Path(row["output_path"]) if row["output_path"] else None
    thumb_path = Path(row["thumbnail_path"]) if row["thumbnail_path"] else None
    srt_path = Path(row["srt_path"]) if row["srt_path"] else None
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "candidate_moment_id": row["candidate_moment_id"],
        "output_path": row["output_path"],
        "output_filename": out_path.name if out_path else None,
        "thumbnail_path": row["thumbnail_path"],
        "thumbnail_filename": thumb_path.name if thumb_path else None,
        "srt_path": row["srt_path"],
        "srt_filename": srt_path.name if srt_path else None,
        "duration_seconds": row["duration_seconds"],
        "width": row["width"],
        "height": row["height"],
        "file_size_bytes": row["file_size_bytes"],
        "captions_enabled": bool(row["captions_enabled"]),
        "status": row["status"],
        "error_message": row["error_message"],
        "created_at": row["created_at"],
    }


class VideoClipper:
    """Handles sequential Phase 4 9:16 vertical Short rendering, SRT subtitles, and thumbnails."""

    def __init__(
        self,
        *,
        db: Database,
        processing_dir: Path,
        exports_dir: Path,
        thumbnails_dir: Path,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        export_width: int = 1080,
        export_height: int = 1920,
        video_preset: str = "veryfast",
        video_crf: int = 23,
        audio_bitrate: str = "128k",
        min_free_disk_gb: float = 5.0,
        render_timeout: int = 300,
        job_lock: threading.Lock | None = None,
    ) -> None:
        self.db = db
        self.processing_dir = Path(processing_dir)
        self.exports_dir = Path(exports_dir)
        self.thumbnails_dir = Path(thumbnails_dir)
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.export_width = int(export_width)
        self.export_height = int(export_height)
        self.video_preset = video_preset
        self.video_crf = int(video_crf)
        self.audio_bitrate = audio_bitrate
        self.min_free_disk_gb = float(min_free_disk_gb)
        self.render_timeout = int(render_timeout)
        self._job_lock = job_lock if job_lock is not None else threading.Lock()

    def recover_stale_clips(self) -> int:
        """Mark any leftover 'rendering' clip rows from a previous crash as 'failed'."""
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                UPDATE exported_clips
                SET status = 'failed',
                    error_message = 'Clip rendering interrupted by server restart.'
                WHERE status = 'rendering';
                """
            )
            return cursor.rowcount

    def _check_disk_space(self) -> None:
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.processing_dir.mkdir(parents=True, exist_ok=True)
        self.thumbnails_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.exports_dir)
        free_gb = usage.free / (1024 ** 3)
        if free_gb < self.min_free_disk_gb:
            raise ClipValidationError(
                f"Insufficient free disk space in {self.exports_dir} ({free_gb:.2f} GB free; minimum {self.min_free_disk_gb:.2f} GB required)."
            )

    def _validate_preconditions(
        self,
        task: dict[str, Any],
        source: dict[str, Any] | None,
        analysis: dict[str, Any] | None,
        moments: list[dict[str, Any]],
        moment_id: int | None,
    ) -> tuple[Path, bool, list[dict[str, Any]]]:
        if task["status"] == "cancelled":
            raise ClipValidationError("Cannot clip a cancelled task; retry it first.")
        if source is None or source["validation_status"] != "valid":
            raise ClipValidationError("Task source must be validated ('valid') before clipping.")
        if source["authorization_status"] != "authorized":
            raise ClipValidationError(
                f"Source authorization_status is '{source['authorization_status']}'; explicit authorization is required before clipping."
            )
        if source["source_type"] != "local_file":
            raise ClipValidationError("Phase 4 clipping requires a validated local_file source.")

        media_path = Path(source["imported_path"] or source["source_value"])
        if not media_path.is_file():
            raise ClipValidationError(f"Source video file not found on disk: {media_path}")

        if analysis is None or analysis["status"] != "completed":
            raise ClipValidationError(
                "Task must have a completed Phase 3 analysis before generating clips."
            )

        if moment_id is not None:
            target_moments = [m for m in moments if m["id"] == moment_id]
            if not target_moments:
                raise ClipNotFoundError(
                    f"Candidate moment #{moment_id} was not found for task #{task['id']}."
                )
        else:
            target_moments = [m for m in moments if m["selected_flag"]]
            if not target_moments:
                raise ClipValidationError(
                    "No candidate moments are selected for clipping. Select at least one moment first."
                )

        self._check_disk_space()
        has_audio = bool((source.get("media_metadata") or {}).get("has_audio", True))
        return media_path, has_audio, target_moments

    def prepare_job(
        self,
        *,
        task: dict[str, Any],
        source: dict[str, Any] | None,
        analysis: dict[str, Any] | None,
        moments: list[dict[str, Any]],
        moment_id: int | None = None,
        captions_enabled: bool = True,
    ) -> tuple[Path, bool, list[dict[str, Any]], list[int], list[dict[str, Any]]]:
        """Acquire the sequential lock, validate inputs, and insert 'rendering' rows."""
        if not self._job_lock.acquire(blocking=False):
            raise ClipConflictError(
                "Another processing or rendering job is already active. Wait for it to finish."
            )

        try:
            media_path, has_audio, target_moments = self._validate_preconditions(
                task, source, analysis, moments, moment_id
            )
            now = utc_now_iso()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            slug = _sanitize_slug(task["title"])
            clip_ids: list[int] = []

            with self.db.connect() as conn:
                active_clip = conn.execute(
                    "SELECT id FROM exported_clips WHERE status = 'rendering' LIMIT 1;"
                ).fetchone()
                active_analysis = conn.execute(
                    "SELECT id FROM analysis_runs WHERE status = 'running' LIMIT 1;"
                ).fetchone()
                if active_clip is not None or active_analysis is not None:
                    raise ClipConflictError(
                        "Another rendering or analysis job is currently active in the database."
                    )

                for idx, m in enumerate(target_moments, start=1):
                    stem = f"task{task['id']}_m{m['id']}_{slug}_{stamp}_{idx}"
                    out_path = self.exports_dir / f"{stem}.mp4"
                    cursor = conn.execute(
                        """
                        INSERT INTO exported_clips (
                            task_id, candidate_moment_id, output_path, thumbnail_path, srt_path,
                            duration_seconds, width, height, file_size_bytes,
                            captions_enabled, status, error_message, created_at
                        )
                        VALUES (?, ?, ?, NULL, NULL, 0, 0, 0, 0, ?, 'rendering', NULL, ?);
                        """,
                        (task["id"], m["id"], str(out_path), 1 if captions_enabled else 0, now),
                    )
                    clip_ids.append(int(cursor.lastrowid))

                conn.execute(
                    "UPDATE tasks SET status = 'processing', progress = 10, error_message = NULL, updated_at = ? WHERE id = ?;",
                    (now, task["id"]),
                )

            segments = analysis["segments"] if analysis else []
            return media_path, has_audio, target_moments, clip_ids, segments
        except Exception:
            self._job_lock.release()
            raise

    def _render_single_clip(
        self,
        *,
        clip_id: int,
        media_path: Path,
        has_audio: bool,
        moment: dict[str, Any],
        segments: list[dict[str, Any]],
        out_path: Path,
        captions_enabled: bool,
    ) -> dict[str, Any]:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        work_dir = self.processing_dir / f"clip_{clip_id}_{stamp}"
        work_dir.mkdir(parents=True, exist_ok=True)
        temp_mp4 = work_dir / "render.mp4"
        stem = out_path.stem
        thumb_path = self.thumbnails_dir / f"{stem}.jpg"
        final_srt_path: Path | None = None

        start_sec = float(moment["start_seconds"])
        end_sec = float(moment["end_seconds"])
        clip_duration = max(0.5, round(end_sec - start_sec, 3))

        try:
            self._check_disk_space()

            vf_parts = [
                f"scale={self.export_width}:{self.export_height}:force_original_aspect_ratio=increase",
                f"crop={self.export_width}:{self.export_height}",
                "setsar=1",
            ]

            if captions_enabled:
                srt_text = build_srt_for_moment(segments, start_sec, end_sec)
                if srt_text:
                    temp_srt = work_dir / "captions.srt"
                    temp_srt.write_text(srt_text, encoding="utf-8")
                    final_srt_path = self.exports_dir / f"{stem}.srt"
                    final_srt_path.write_text(srt_text, encoding="utf-8")
                    style = (
                        "FontName=Arial,FontSize=20,Bold=1,PrimaryColour=&H00FFFFFF,"
                        "OutlineColour=&H00000000,BackColour=&H80000000,"
                        "BorderStyle=1,Outline=3,Shadow=1,Alignment=2,MarginV=75"
                    )
                    vf_parts.append(f"subtitles=captions.srt:force_style='{style}'")

            vf_arg = ",".join(vf_parts)

            cmd = [
                self.ffmpeg_bin,
                "-y",
                "-ss",
                f"{start_sec:.3f}",
                "-i",
                str(media_path),
                "-t",
                f"{clip_duration:.3f}",
                "-vf",
                vf_arg,
                "-c:v",
                "libx264",
                "-preset",
                self.video_preset,
                "-crf",
                str(self.video_crf),
                "-pix_fmt",
                "yuv420p",
                "-threads",
                "4",
            ]
            if has_audio:
                cmd.extend(["-c:a", "aac", "-b:a", self.audio_bitrate, "-ar", "44100", "-ac", "2"])
            else:
                cmd.append("-an")
            cmd.extend(["-movflags", "+faststart", str(temp_mp4)])

            proc = subprocess.run(
                cmd,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=self.render_timeout,
                check=False,
            )
            if proc.returncode != 0 or not temp_mp4.is_file() or temp_mp4.stat().st_size == 0:
                tail = (proc.stderr or "").strip().splitlines()[-3:]
                detail = " | ".join(tail) if tail else f"exit code {proc.returncode}"
                raise RuntimeError(f"FFmpeg clip render failed: {detail}")

            shutil.move(str(temp_mp4), str(out_path))

            # Extract preview thumbnail frame from exported Short
            thumb_time = min(1.0, max(0.1, clip_duration / 2.0))
            thumb_cmd = [
                self.ffmpeg_bin,
                "-y",
                "-ss",
                f"{thumb_time:.3f}",
                "-i",
                str(out_path),
                "-vframes",
                "1",
                "-q:v",
                "3",
                str(thumb_path),
            ]
            thumb_proc = subprocess.run(
                thumb_cmd,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            saved_thumb: str | None = (
                str(thumb_path)
                if thumb_proc.returncode == 0 and thumb_path.is_file() and thumb_path.stat().st_size > 0
                else None
            )

            # Verify final rendered output via FFprobe
            meta = inspect_video_ffprobe(out_path, ffprobe_bin=self.ffprobe_bin, timeout=20)
            if meta["width"] != self.export_width or meta["height"] != self.export_height:
                raise RuntimeError(
                    f"Exported resolution {meta['width']}x{meta['height']} does not match {self.export_width}x{self.export_height}."
                )

            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE exported_clips
                    SET thumbnail_path = ?,
                        srt_path = ?,
                        duration_seconds = ?,
                        width = ?,
                        height = ?,
                        file_size_bytes = ?,
                        status = 'completed',
                        error_message = NULL
                    WHERE id = ?;
                    """,
                    (
                        saved_thumb,
                        str(final_srt_path) if final_srt_path else None,
                        meta["duration_seconds"],
                        meta["width"],
                        meta["height"],
                        meta["file_size_bytes"],
                        clip_id,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM exported_clips WHERE id = ?;", (clip_id,)
                ).fetchone()
            return _row_to_clip_dict(row)

        except Exception as exc:
            err_msg = str(exc)
            if out_path.exists():
                try:
                    out_path.unlink()
                except OSError:
                    pass
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE exported_clips
                    SET status = 'failed',
                        error_message = ?
                    WHERE id = ?;
                    """,
                    (err_msg, clip_id),
                )
            raise
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def execute_prepared_job(
        self,
        *,
        task: dict[str, Any],
        media_path: Path,
        has_audio: bool,
        moments: list[dict[str, Any]],
        clip_ids: list[int],
        segments: list[dict[str, Any]],
        captions_enabled: bool = True,
        log_cb: Callable[[str, str, str, int | None], Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Render all prepared moments sequentially and release the processing lock."""
        results: list[dict[str, Any]] = []
        total = len(clip_ids)
        try:
            for idx, (clip_id, moment) in enumerate(zip(clip_ids, moments), start=1):
                with self.db.connect() as conn:
                    row = conn.execute(
                        "SELECT output_path FROM exported_clips WHERE id = ?;", (clip_id,)
                    ).fetchone()
                out_path = Path(row["output_path"])

                if log_cb:
                    log_cb(
                        "INFO",
                        "Clipper",
                        f"Rendering Short #{clip_id} ({idx}/{total}) for task #{task['id']} [{moment['start_seconds']}s - {moment['end_seconds']}s, captions={captions_enabled}].",
                        task["id"],
                    )

                clip_record = self._render_single_clip(
                    clip_id=clip_id,
                    media_path=media_path,
                    has_audio=has_audio,
                    moment=moment,
                    segments=segments,
                    out_path=out_path,
                    captions_enabled=captions_enabled,
                )
                results.append(clip_record)

                pct = 10 + int((idx / max(total, 1)) * 85)
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE tasks SET progress = ?, updated_at = ? WHERE id = ?;",
                        (pct, utc_now_iso(), task["id"]),
                    )

            now = utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'completed', progress = 100, error_message = NULL, updated_at = ? WHERE id = ?;",
                    (now, task["id"]),
                )

            if log_cb:
                log_cb(
                    "INFO",
                    "Clipper",
                    f"Exported {len(results)} vertical Short(s) for task #{task['id']}.",
                    task["id"],
                )
            return results

        except Exception as exc:
            err_msg = str(exc)
            now = utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE exported_clips
                    SET status = 'failed',
                        error_message = COALESCE(error_message, 'Aborted after previous clip render error.')
                    WHERE id IN ({}) AND status = 'rendering';
                    """.format(",".join("?" for _ in clip_ids)),
                    tuple(clip_ids),
                )
                conn.execute(
                    "UPDATE tasks SET status = 'failed', error_message = ?, updated_at = ? WHERE id = ?;",
                    (err_msg, now, task["id"]),
                )
            if log_cb:
                log_cb(
                    "ERROR",
                    "Clipper",
                    f"Clip rendering failed for task #{task['id']}: {err_msg}",
                    task["id"],
                )
            raise
        finally:
            self._job_lock.release()

    def list_clips_for_task(self, task_id: int) -> list[dict[str, Any]]:
        """List all exported clips for a given task newest-first."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM exported_clips WHERE task_id = ? ORDER BY id DESC;",
                (task_id,),
            ).fetchall()
        return [_row_to_clip_dict(r) for r in rows]

    def list_all_clips(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List exported clips across all tasks newest-first."""
        if limit < 1 or limit > 500:
            raise ClipValidationError("limit must be between 1 and 500.")
        params: list[Any] = []
        where = ""
        if status and status != "all":
            if status not in ("rendering", "completed", "failed"):
                raise ClipValidationError(f"Invalid clip status filter '{status}'.")
            where = "WHERE status = ?"
            params.append(status)
        params.append(limit)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM exported_clips {where} ORDER BY id DESC LIMIT ?;",
                tuple(params),
            ).fetchall()
        return [_row_to_clip_dict(r) for r in rows]
