"""Phase 3 Video Analysis agent: FFmpeg audio extraction, Whisper transcription, and moment selection."""

from __future__ import annotations

from datetime import datetime, timezone
import gc
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any, Callable

from engine.db import Database, utc_now_iso

HOOK_WORDS = frozenset(
    {
        "how",
        "why",
        "what",
        "secret",
        "mistake",
        "never",
        "always",
        "best",
        "worst",
        "actually",
        "wait",
        "look",
        "crazy",
        "insane",
        "tip",
        "truth",
        "reason",
        "problem",
        "trick",
        "watch",
        "remember",
        "stop",
        "start",
    }
)

NICHE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Gaming highlights": ("game", "play", "player", "clutch", "win", "boss", "level", "fps", "match", "kill", "rank", "score", "team"),
    "Streamer highlights": ("chat", "stream", "clip", "reaction", "live", "donate", "sub", "game", "funny", "wait"),
    "Funny gaming moments": ("funny", "laugh", "fail", "lol", "bro", "wait", "what", "glitch", "troll", "oops", "game"),
    "Podcasts": ("think", "agree", "story", "opinion", "believe", "people", "question", "podcast", "talk", "experience"),
    "Interviews": ("question", "answer", "asked", "career", "journey", "advice", "story", "learned", "tell"),
    "Educational content": ("learn", "explain", "example", "step", "means", "because", "works", "understand", "concept", "fact"),
    "Entertainment": ("story", "crazy", "wild", "amazing", "show", "watch", "moment", "funny", "reaction"),
    "Commentary": ("issue", "opinion", "think", "actually", "problem", "news", "point", "debate", "truth"),
    "Interesting discussions": ("idea", "perspective", "why", "question", "interesting", "thought", "debate", "future"),
    "Technology content": ("tech", "ai", "code", "python", "model", "software", "app", "system", "device", "cpu", "server", "data", "tool"),
    "General informative clips": ("fact", "know", "how", "why", "guide", "tip", "important", "reason", "summary"),
}

STOPWORDS = frozenset(
    {"the", "and", "for", "that", "this", "with", "from", "your", "have", "are", "was", "were", "will", "just", "into", "about", "create", "make", "best", "shorts", "video", "clip", "clips", "analyze"}
)


class AnalysisValidationError(ValueError):
    """Raised when analysis preconditions or parameters fail validation."""


class AnalysisConflictError(RuntimeError):
    """Raised when attempting to run concurrent analysis jobs."""


class AnalysisNotFoundError(LookupError):
    """Raised when an analysis run or candidate moment does not exist."""


def extract_audio_wav(
    video_path: Path,
    wav_path: Path,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 120,
) -> Path:
    """Extract a lightweight 16 kHz mono PCM WAV file for local Whisper transcription."""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-acodec",
        "pcm_s16le",
        str(wav_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"FFmpeg executable '{ffmpeg_bin}' was not found.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"FFmpeg audio extraction timed out after {timeout}s.") from exc

    if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size == 0:
        detail = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit code {proc.returncode}"]
        raise RuntimeError(f"FFmpeg audio extraction failed: {detail[0]}")

    return wav_path


def run_local_whisper(
    wav_path: Path,
    model_name: str = "base",
    download_root: Path | None = None,
    fp16: bool = False,
) -> dict[str, Any]:
    """Run local CPU-only OpenAI Whisper transcription and release the model afterward."""
    import whisper  # Imported lazily to keep dashboard startup fast and memory low

    model = None
    try:
        load_kwargs: dict[str, Any] = {"device": "cpu"}
        if download_root is not None:
            download_root.mkdir(parents=True, exist_ok=True)
            load_kwargs["download_root"] = str(download_root)
        model = whisper.load_model(model_name, **load_kwargs)
        result = model.transcribe(str(wav_path), fp16=fp16, verbose=False)
        return result
    finally:
        if model is not None:
            del model
        gc.collect()


def normalize_whisper_segments(raw_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize Whisper segments into clean timestamped dictionaries."""
    normalized: list[dict[str, Any]] = []
    for idx, seg in enumerate(raw_segments or []):
        text = " ".join(str(seg.get("text") or "").split())
        if not text:
            continue
        start = max(0.0, round(float(seg.get("start", 0.0)), 2))
        end = max(start, round(float(seg.get("end", start)), 2))
        if end <= start:
            continue
        normalized.append(
            {
                "id": len(normalized),
                "start": start,
                "end": end,
                "text": text,
            }
        )
    return normalized


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _ends_sentence(text: str) -> bool:
    return bool(text.rstrip().endswith((".", "!", "?")))


def _overlap_ratio(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    inter = max(0.0, min(a_end, b_end) - max(a_start, b_start))
    if inter <= 0.0:
        return 0.0
    shortest = min(a_end - a_start, b_end - b_start)
    return inter / shortest if shortest > 0 else 0.0


def _score_window(
    window_segs: list[dict[str, Any]],
    *,
    clean_start: bool,
    clean_end: bool,
    niche: str,
    instruction: str,
    target_duration: float,
) -> tuple[float, str]:
    start = window_segs[0]["start"]
    end = window_segs[-1]["end"]
    duration = round(end - start, 2)
    full_excerpt = " ".join(s["text"] for s in window_segs)
    words = _tokenize(full_excerpt)
    word_count = len(words)
    wps = word_count / max(duration, 0.1)

    score = 35.0
    reasons: list[str] = [f"{duration:.1f}s segment"]

    # Duration fit around target (e.g. 35s)
    dist = abs(duration - target_duration)
    score += max(0.0, 18.0 - (dist * 0.6))

    # Speech pacing sweet spot: 1.8 - 3.6 words/sec
    if 1.8 <= wps <= 3.6:
        score += 18.0
        reasons.append(f"clear pacing ({wps:.1f} w/s)")
    elif 1.1 <= wps <= 4.3:
        score += 10.0
        reasons.append(f"moderate pacing ({wps:.1f} w/s)")
    else:
        score += 2.0

    # Opening hook cues in first 2 segments
    opening_text = " ".join(s["text"] for s in window_segs[:2])
    opening_tokens = set(_tokenize(opening_text))
    hook_hits = opening_tokens & HOOK_WORDS
    if "?" in opening_text or hook_hits:
        score += 14.0
        reasons.append("strong opening hook")
    if clean_start:
        score += 6.0
    if clean_end:
        score += 9.0
        reasons.append("complete sentence ending")

    # Niche + instruction keyword relevance
    niche_words = set(NICHE_KEYWORDS.get(niche, ()))
    instr_words = {w for w in _tokenize(instruction) if len(w) >= 4 and w not in STOPWORDS}
    window_vocab = set(words)
    niche_hits = len(window_vocab & niche_words)
    instr_hits = len(window_vocab & instr_words)
    if niche_hits or instr_hits:
        score += min(15.0, (niche_hits * 4.0) + (instr_hits * 5.0))
        reasons.append("niche/instruction match")

    return round(min(100.0, score), 2), "; ".join(reasons)


def select_candidate_moments(
    segments: list[dict[str, Any]],
    *,
    niche: str,
    instruction: str,
    requested_shorts: int = 3,
    min_clip_seconds: float = 15.0,
    max_clip_seconds: float = 58.0,
    target_clip_seconds: float = 35.0,
) -> list[dict[str, Any]]:
    """Identify and deterministically rank non-overlapping candidate Shorts windows."""
    if not segments:
        return []

    n = len(segments)
    candidates: list[dict[str, Any]] = []

    def _collect_windows(min_dur: float, max_dur: float, fallback_note: str = "") -> None:
        for i in range(n):
            start = segments[i]["start"]
            clean_start = (
                i == 0
                or _ends_sentence(segments[i - 1]["text"])
                or (start - segments[i - 1]["end"]) >= 0.5
            )
            for j in range(i, n):
                end = segments[j]["end"]
                duration = round(end - start, 2)
                if duration > max_dur:
                    break
                if duration < min_dur:
                    continue

                clean_end = (
                    j == n - 1
                    or _ends_sentence(segments[j]["text"])
                    or (segments[j + 1]["start"] - end) >= 0.5
                )
                window_segs = segments[i : j + 1]
                score, reason = _score_window(
                    window_segs,
                    clean_start=clean_start,
                    clean_end=clean_end,
                    niche=niche,
                    instruction=instruction,
                    target_duration=target_clip_seconds,
                )
                if fallback_note:
                    reason = f"{reason}; {fallback_note}"
                excerpt = " ".join(s["text"] for s in window_segs)
                candidates.append(
                    {
                        "start_seconds": start,
                        "end_seconds": end,
                        "duration_seconds": duration,
                        "excerpt": excerpt,
                        "score": score,
                        "selection_reason": reason,
                    }
                )

    _collect_windows(min_clip_seconds, max_clip_seconds)

    # Short-clip fallback if total speech is under min_clip_seconds
    if not candidates:
        total_span = segments[-1]["end"] - segments[0]["start"]
        fallback_min = min(5.0, max(1.0, total_span))
        _collect_windows(
            fallback_min,
            max_clip_seconds,
            fallback_note=f"short-speech fallback (<{int(min_clip_seconds)}s target)",
        )

    candidates.sort(key=lambda c: (-c["score"], c["start_seconds"]))

    max_keep = max(requested_shorts * 2, 5)
    selected: list[dict[str, Any]] = []
    for cand in candidates:
        if any(
            _overlap_ratio(
                cand["start_seconds"],
                cand["end_seconds"],
                kept["start_seconds"],
                kept["end_seconds"],
            )
            > 0.35
            for kept in selected
        ):
            continue
        selected.append(cand)
        if len(selected) >= max_keep:
            break

    for idx, cand in enumerate(selected):
        cand["selected_flag"] = 1 if idx < requested_shorts else 0

    return selected


def _row_to_analysis_dict(row: Any) -> dict[str, Any]:
    raw_segments = row["segments_json"]
    try:
        segments = json.loads(raw_segments) if raw_segments else []
    except json.JSONDecodeError:
        segments = []
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "source_id": row["source_id"],
        "model_name": row["model_name"],
        "language": row["language"],
        "status": row["status"],
        "full_text": row["full_text"],
        "segments": segments,
        "duration_seconds": row["duration_seconds"],
        "error_message": row["error_message"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def _row_to_moment_dict(row: Any) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "analysis_id": row["analysis_id"],
        "start_seconds": row["start_seconds"],
        "end_seconds": row["end_seconds"],
        "duration_seconds": row["duration_seconds"],
        "excerpt": row["excerpt"],
        "score": row["score"],
        "selection_reason": row["selection_reason"],
        "selected_flag": bool(row["selected_flag"]),
        "ai_score": row["ai_score"] if "ai_score" in keys else None,
        "ai_rationale": row["ai_rationale"] if "ai_rationale" in keys else None,
        "ai_model": row["ai_model"] if "ai_model" in keys else None,
        "ai_ranked_at": row["ai_ranked_at"] if "ai_ranked_at" in keys else None,
        "created_at": row["created_at"],
    }


class VideoAnalyzer:
    """Coordinates sequential Phase 3 Whisper transcription and candidate moment ranking."""

    def __init__(
        self,
        *,
        db: Database,
        processing_dir: Path,
        whisper_models_dir: Path,
        ffmpeg_bin: str = "ffmpeg",
        default_model: str = "base",
        allowed_models: tuple[str, ...] | list[str] = ("tiny", "base", "small"),
        fp16: bool = False,
        min_free_disk_gb: float = 5.0,
        ffmpeg_timeout: int = 120,
        min_clip_seconds: float = 15.0,
        max_clip_seconds: float = 58.0,
        target_clip_seconds: float = 35.0,
        transcribe_fn: Callable[[Path, str], dict[str, Any]] | None = None,
        job_lock: threading.Lock | None = None,
    ) -> None:
        self.db = db
        self.processing_dir = Path(processing_dir)
        self.whisper_models_dir = Path(whisper_models_dir)
        self.ffmpeg_bin = ffmpeg_bin
        self.default_model = default_model
        self.allowed_models = tuple(allowed_models)
        self.fp16 = bool(fp16)
        self.min_free_disk_gb = float(min_free_disk_gb)
        self.ffmpeg_timeout = int(ffmpeg_timeout)
        self.min_clip_seconds = float(min_clip_seconds)
        self.max_clip_seconds = float(max_clip_seconds)
        self.target_clip_seconds = float(target_clip_seconds)
        self._transcribe_fn = transcribe_fn
        self._job_lock = job_lock if job_lock is not None else threading.Lock()

    def recover_stale_runs(self) -> int:
        """Mark any leftover 'running' analysis jobs from a prior crash as failed."""
        now = utc_now_iso()
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                UPDATE analysis_runs
                SET status = 'failed',
                    error_message = 'Interrupted by server restart before completion.',
                    completed_at = ?
                WHERE status = 'running';
                """,
                (now,),
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    error_message = 'Analysis interrupted by server restart.',
                    updated_at = ?
                WHERE status = 'processing';
                """,
                (now,),
            )
            return cursor.rowcount

    def validate_model_name(self, model_name: str | None) -> str:
        chosen = (model_name or self.default_model).strip()
        if chosen not in self.allowed_models:
            raise AnalysisValidationError(
                f"Unsupported Whisper model '{chosen}'. Allowed: {', '.join(self.allowed_models)}."
            )
        return chosen

    def _validate_preconditions(
        self, task: dict[str, Any], source: dict[str, Any] | None
    ) -> Path:
        if task["status"] == "cancelled":
            raise AnalysisValidationError("Cannot analyze a cancelled task; retry it first.")
        if source is None:
            raise AnalysisValidationError(
                "Task has no source record. Validate the source in Phase 2 before analyzing."
            )
        if source["validation_status"] != "valid":
            raise AnalysisValidationError(
                f"Source validation_status is '{source['validation_status']}'; must be 'valid' before analysis."
            )
        if source["authorization_status"] == "rejected":
            raise AnalysisValidationError(
                "Source authorization is 'rejected'; analysis is not permitted."
            )
        if source["authorization_status"] != "authorized":
            raise AnalysisValidationError(
                f"Source authorization_status is '{source['authorization_status']}'; explicit owner authorization with a license/permission note is required before analysis."
            )
        if source["source_type"] != "local_file":
            raise AnalysisValidationError(
                "Phase 3 local Whisper analysis currently requires a validated local_file source."
            )

        media_path = Path(source["imported_path"] or source["source_value"])
        if not media_path.is_file():
            raise AnalysisValidationError(f"Source video file not found on disk: {media_path}")

        meta = source.get("media_metadata") or {}
        if meta.get("has_audio") is False:
            raise AnalysisValidationError("Source video has no audio stream to transcribe.")

        self.processing_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.processing_dir)
        free_gb = usage.free / (1024 ** 3)
        if free_gb < self.min_free_disk_gb:
            raise AnalysisValidationError(
                f"Insufficient free disk space in {self.processing_dir} ({free_gb:.2f} GB free; minimum {self.min_free_disk_gb:.2f} GB required)."
            )

        return media_path

    def prepare_run(
        self,
        task: dict[str, Any],
        source: dict[str, Any] | None,
        model_name: str | None = None,
    ) -> tuple[int, Path, str]:
        """Acquire the sequential analysis lock, validate inputs, and insert a 'running' record."""
        if not self._job_lock.acquire(blocking=False):
            raise AnalysisConflictError(
                "Another video analysis job is already running. Wait for it to finish before starting a new one."
            )
        try:
            chosen_model = self.validate_model_name(model_name)
            media_path = self._validate_preconditions(task, source)

            now = utc_now_iso()
            with self.db.connect() as conn:
                active = conn.execute(
                    "SELECT id FROM analysis_runs WHERE status = 'running' LIMIT 1;"
                ).fetchone()
                if active is not None:
                    raise AnalysisConflictError(
                        "Another video analysis job is already running in the database."
                    )

                cursor = conn.execute(
                    """
                    INSERT INTO analysis_runs (
                        task_id, source_id, model_name, status, full_text, created_at
                    )
                    VALUES (?, ?, ?, 'running', '', ?);
                    """,
                    (task["id"], source["id"] if source else None, chosen_model, now),
                )
                analysis_id = int(cursor.lastrowid)
                conn.execute(
                    "UPDATE tasks SET status = 'processing', progress = 10, error_message = NULL, updated_at = ? WHERE id = ?;",
                    (now, task["id"]),
                )
            return analysis_id, media_path, chosen_model
        except Exception:
            self._job_lock.release()
            raise

    def execute_prepared_run(
        self,
        *,
        analysis_id: int,
        task: dict[str, Any],
        media_path: Path,
        model_name: str,
        log_cb: Callable[[str, str, str, int | None], Any] | None = None,
    ) -> dict[str, Any]:
        """Execute audio extraction, Whisper transcription, moment selection, and cleanup."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        wav_path = self.processing_dir / f"task_{task['id']}_{analysis_id}_{stamp}.wav"

        def _update_task_progress(progress: int) -> None:
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE tasks SET progress = ?, updated_at = ? WHERE id = ?;",
                    (progress, utc_now_iso(), task["id"]),
                )

        try:
            if log_cb:
                log_cb(
                    "INFO",
                    "Analyzer",
                    f"Extracting 16kHz mono WAV for task #{task['id']} (model={model_name}).",
                    task["id"],
                )

            extract_audio_wav(
                media_path,
                wav_path,
                ffmpeg_bin=self.ffmpeg_bin,
                timeout=self.ffmpeg_timeout,
            )
            _update_task_progress(45)

            if self._transcribe_fn is not None:
                raw_result = self._transcribe_fn(wav_path, model_name)
            else:
                raw_result = run_local_whisper(
                    wav_path,
                    model_name=model_name,
                    download_root=self.whisper_models_dir,
                    fp16=self.fp16,
                )
            _update_task_progress(85)

            segments = normalize_whisper_segments(raw_result.get("segments") or [])
            full_text = " ".join(
                str(raw_result.get("text") or " ".join(s["text"] for s in segments)).split()
            )
            language = str(raw_result.get("language") or "unknown")
            duration_seconds = round(segments[-1]["end"], 2) if segments else 0.0

            moments = select_candidate_moments(
                segments,
                niche=task["niche"],
                instruction=task["instruction"],
                requested_shorts=int(task["requested_shorts"]),
                min_clip_seconds=self.min_clip_seconds,
                max_clip_seconds=self.max_clip_seconds,
                target_clip_seconds=self.target_clip_seconds,
            )

            now = utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE analysis_runs
                    SET language = ?,
                        status = 'completed',
                        full_text = ?,
                        segments_json = ?,
                        duration_seconds = ?,
                        completed_at = ?
                    WHERE id = ?;
                    """,
                    (
                        language,
                        full_text,
                        json.dumps(segments, ensure_ascii=False),
                        duration_seconds,
                        now,
                        analysis_id,
                    ),
                )
                for m in moments:
                    conn.execute(
                        """
                        INSERT INTO candidate_moments (
                            task_id, analysis_id, start_seconds, end_seconds,
                            duration_seconds, excerpt, score, selection_reason,
                            selected_flag, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            task["id"],
                            analysis_id,
                            m["start_seconds"],
                            m["end_seconds"],
                            m["duration_seconds"],
                            m["excerpt"],
                            m["score"],
                            m["selection_reason"],
                            int(m["selected_flag"]),
                            now,
                        ),
                    )
                conn.execute(
                    "UPDATE tasks SET status = 'completed', progress = 100, error_message = NULL, updated_at = ? WHERE id = ?;",
                    (now, task["id"]),
                )

            if log_cb:
                log_cb(
                    "INFO",
                    "Analyzer",
                    f"Analysis #{analysis_id} completed for task #{task['id']}: {len(segments)} segments, {len(moments)} candidate moments (lang={language}).",
                    task["id"],
                )

            return self.get_task_analysis(task["id"])

        except Exception as exc:
            now = utc_now_iso()
            err_msg = str(exc)
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE analysis_runs
                    SET status = 'failed',
                        error_message = ?,
                        completed_at = ?
                    WHERE id = ?;
                    """,
                    (err_msg, now, analysis_id),
                )
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'failed',
                        error_message = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (err_msg, now, task["id"]),
                )
            if log_cb:
                log_cb(
                    "ERROR",
                    "Analyzer",
                    f"Analysis #{analysis_id} failed for task #{task['id']}: {err_msg}",
                    task["id"],
                )
            raise
        finally:
            if wav_path.exists():
                try:
                    wav_path.unlink()
                except OSError:
                    pass
            self._job_lock.release()

    def get_task_analysis(self, task_id: int) -> dict[str, Any]:
        """Fetch the latest analysis run and candidate moments for a task."""
        with self.db.connect() as conn:
            run_row = conn.execute(
                "SELECT * FROM analysis_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1;",
                (task_id,),
            ).fetchone()
            if run_row is None:
                return {"analysis": None, "moments": []}

            moment_rows = conn.execute(
                """
                SELECT * FROM candidate_moments
                WHERE analysis_id = ?
                ORDER BY COALESCE(ai_score, score) DESC, start_seconds ASC;
                """,
                (run_row["id"],),
            ).fetchall()

        return {
            "analysis": _row_to_analysis_dict(run_row),
            "moments": [_row_to_moment_dict(r) for r in moment_rows],
        }

    def set_moment_selected(self, moment_id: int, selected: bool) -> dict[str, Any]:
        """Update selected_flag for a candidate moment."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM candidate_moments WHERE id = ?;", (moment_id,)
            ).fetchone()
            if row is None:
                raise AnalysisNotFoundError(f"Candidate moment #{moment_id} was not found.")
            conn.execute(
                "UPDATE candidate_moments SET selected_flag = ? WHERE id = ?;",
                (1 if selected else 0, moment_id),
            )
            updated = conn.execute(
                "SELECT * FROM candidate_moments WHERE id = ?;", (moment_id,)
            ).fetchone()
        return _row_to_moment_dict(updated)
