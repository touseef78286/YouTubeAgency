"""Phase 2 video input validation, FFprobe inspection, and source authorization."""

from __future__ import annotations

from datetime import datetime, timezone
from fractions import Fraction
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from engine.db import Database, utc_now_iso

VALID_AUTHORIZATION_STATUSES = ("pending", "authorized", "rejected", "unverified")
VALID_VALIDATION_STATUSES = ("pending", "valid", "invalid", "unreachable", "rejected")
DEFAULT_VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")


class SourceValidationError(ValueError):
    """Raised when source validation input parameters are malformed."""


class SourceNotFoundError(LookupError):
    """Raised when a requested source record does not exist."""


def parse_fps(rate_str: str | None) -> float | None:
    """Parse an FFprobe frame-rate fraction such as '30/1' or '30000/1001'."""
    if not rate_str or not isinstance(rate_str, str):
        return None
    rate_str = rate_str.strip()
    if not rate_str or rate_str in ("0/0", "0"):
        return None
    try:
        value = float(Fraction(rate_str))
        return round(value, 3) if value > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def inspect_video_ffprobe(
    file_path: Path | str,
    ffprobe_bin: str = "ffprobe",
    timeout: int = 15,
) -> dict[str, Any]:
    """Run read-only FFprobe inspection on a local video file."""
    path = Path(file_path)
    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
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
        raise RuntimeError(f"FFprobe executable '{ffprobe_bin}' was not found.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"FFprobe timed out after {timeout}s.") from exc

    if proc.returncode != 0:
        err_detail = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        raise ValueError(f"FFprobe could not read media file: {err_detail}")

    try:
        probe = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("FFprobe returned invalid JSON output.") from exc

    streams = probe.get("streams") or []
    fmt = probe.get("format") or {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if not video_stream:
        raise ValueError("No video stream found in media file.")

    width = _safe_int(video_stream.get("width")) or 0
    height = _safe_int(video_stream.get("height")) or 0
    if width <= 0 or height <= 0:
        raise ValueError("Video stream has invalid dimensions.")

    duration = _safe_float(fmt.get("duration"))
    if duration is None or duration <= 0:
        duration = _safe_float(video_stream.get("duration"))
    if duration is None or duration <= 0:
        raise ValueError("Video duration could not be determined or is zero.")

    fps = parse_fps(video_stream.get("avg_frame_rate")) or parse_fps(
        video_stream.get("r_frame_rate")
    )
    file_size = _safe_int(fmt.get("size"))
    if file_size is None and path.is_file():
        file_size = path.stat().st_size

    return {
        "duration_seconds": round(duration, 3),
        "width": width,
        "height": height,
        "fps": fps,
        "video_codec": str(video_stream.get("codec_name") or "unknown"),
        "has_audio": audio_stream is not None,
        "audio_codec": str(audio_stream.get("codec_name")) if audio_stream else None,
        "audio_sample_rate": _safe_int(audio_stream.get("sample_rate")) if audio_stream else None,
        "audio_channels": _safe_int(audio_stream.get("channels")) if audio_stream else None,
        "container_format": str(fmt.get("format_name") or "unknown"),
        "file_size_bytes": file_size or 0,
        "bit_rate": _safe_int(fmt.get("bit_rate")),
    }


def _open_url(req: Request, hostname: str | None, timeout: int):
    if hostname in ("127.0.0.1", "localhost", "::1"):
        opener = build_opener(ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urlopen(req, timeout=timeout)


def check_url_reachability(url: str, timeout: int = 5) -> dict[str, Any]:
    """Perform a basic, non-invasive HTTP reachability check without bypassing restrictions."""
    parsed = urlparse(url)
    headers = {"User-Agent": "YouTubeAgency/0.2 (Local Phase 2 Validator)"}
    checked_at = utc_now_iso()

    def _attempt(method: str, extra_headers: dict[str, str] | None = None):
        req_headers = dict(headers)
        if extra_headers:
            req_headers.update(extra_headers)
        req = Request(url, headers=req_headers, method=method)
        return _open_url(req, parsed.hostname, timeout)

    try:
        try:
            resp_ctx = _attempt("HEAD")
        except HTTPError as head_err:
            if head_err.code == 405:
                resp_ctx = _attempt("GET", {"Range": "bytes=0-0"})
            else:
                raise

        with resp_ctx as resp:
            status_code = int(getattr(resp, "status", 200))
            content_type = str(resp.headers.get("Content-Type") or "")
            content_length = _safe_int(resp.headers.get("Content-Length"))
            final_url = str(resp.geturl() or url)
            is_direct_media = content_type.lower().startswith(("video/", "audio/"))
            return {
                "validation_status": "valid",
                "validation_error": None,
                "metadata": {
                    "url": url,
                    "final_url": final_url,
                    "reachable": True,
                    "http_status": status_code,
                    "content_type": content_type,
                    "content_length": content_length,
                    "is_direct_media": is_direct_media,
                    "checked_at": checked_at,
                    "note": (
                        "Direct media URL reachable."
                        if is_direct_media
                        else "URL reachable; stream download/extraction is not performed automatically and reuse rights are not assumed."
                    ),
                },
            }
    except HTTPError as err:
        code = int(err.code)
        restricted = code in (401, 403)
        status = "rejected" if restricted else "unreachable"
        error_msg = (
            f"Access restricted or forbidden (HTTP {code}); YouTubeAgency will not bypass access controls."
            if restricted
            else f"URL returned HTTP {code}."
        )
        return {
            "validation_status": status,
            "validation_error": error_msg,
            "metadata": {
                "url": url,
                "final_url": url,
                "reachable": False,
                "http_status": code,
                "content_type": str(err.headers.get("Content-Type") or "") if err.headers else "",
                "content_length": None,
                "is_direct_media": False,
                "checked_at": checked_at,
                "note": error_msg,
            },
        }
    except (URLError, TimeoutError, OSError, ValueError) as err:
        error_msg = f"URL unreachable: {err}"
        return {
            "validation_status": "unreachable",
            "validation_error": error_msg,
            "metadata": {
                "url": url,
                "final_url": url,
                "reachable": False,
                "http_status": None,
                "content_type": "",
                "content_length": None,
                "is_direct_media": False,
                "checked_at": checked_at,
                "note": error_msg,
            },
        }


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "video.mp4"


def safe_copy_to_incoming(
    source_path: Path,
    incoming_dir: Path,
    min_free_disk_gb: float = 5.0,
) -> Path:
    """Safely copy a verified local video into media/incoming without altering the original."""
    if not source_path.is_file():
        raise SourceValidationError(f"Source file does not exist: {source_path}")

    incoming_dir.mkdir(parents=True, exist_ok=True)
    file_size = source_path.stat().st_size
    usage = shutil.disk_usage(incoming_dir)
    min_free_bytes = int(float(min_free_disk_gb) * (1024 ** 3))

    if (usage.free - file_size) < min_free_bytes:
        free_gb = round(usage.free / (1024 ** 3), 2)
        size_gb = round(file_size / (1024 ** 3), 3)
        raise ValueError(
            f"Insufficient free space in {incoming_dir} ({free_gb} GB free) to safely copy {size_gb} GB while preserving the {min_free_disk_gb} GB safety buffer."
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_name = _sanitize_filename(source_path.name)
    candidate = incoming_dir / f"{stamp}_{safe_name}"
    counter = 1
    while candidate.exists():
        candidate = incoming_dir / f"{stamp}_{counter}_{safe_name}"
        counter += 1

    shutil.copy2(source_path, candidate)
    return candidate


def _row_to_source_dict(row: Any) -> dict[str, Any]:
    raw_meta = row["media_metadata_json"]
    try:
        parsed_meta = json.loads(raw_meta) if raw_meta else None
    except json.JSONDecodeError:
        parsed_meta = None

    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "source_type": row["source_type"],
        "source_value": row["source_value"],
        "authorization_status": row["authorization_status"],
        "license_or_permission_note": row["license_or_permission_note"],
        "media_metadata_json": raw_meta,
        "media_metadata": parsed_meta,
        "imported_path": row["imported_path"],
        "validation_status": row["validation_status"],
        "validation_error": row["validation_error"],
        "verified_at": row["verified_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class SourceValidator:
    """Validates local/URL media sources and persists authorization records in SQLite."""

    def __init__(
        self,
        db: Database,
        incoming_dir: Path,
        ffprobe_bin: str = "ffprobe",
        supported_extensions: tuple[str, ...] | list[str] = DEFAULT_VIDEO_EXTENSIONS,
        min_free_disk_gb: float = 5.0,
        ffprobe_timeout: int = 15,
        url_timeout: int = 5,
    ) -> None:
        self.db = db
        self.incoming_dir = Path(incoming_dir)
        self.ffprobe_bin = ffprobe_bin
        self.supported_extensions = tuple(ext.lower() for ext in supported_extensions)
        self.min_free_disk_gb = float(min_free_disk_gb)
        self.ffprobe_timeout = int(ffprobe_timeout)
        self.url_timeout = int(url_timeout)

    def _validate_auth_inputs(
        self, authorization_status: str | None, license_note: str | None
    ) -> tuple[str, str]:
        status = (authorization_status or "unverified").strip().lower()
        if status not in VALID_AUTHORIZATION_STATUSES:
            raise SourceValidationError(
                f"authorization_status must be one of: {', '.join(VALID_AUTHORIZATION_STATUSES)}."
            )
        note = (license_note or "").strip()
        if len(note) > 1000:
            raise SourceValidationError("license_or_permission_note must not exceed 1000 characters.")
        if status in ("authorized", "rejected") and not note:
            raise SourceValidationError(
                f"license_or_permission_note is required when authorization_status is '{status}'."
            )
        return status, note

    def create_pending_record(
        self,
        task_id: int | None,
        source_type: str,
        source_value: str,
        authorization_status: str = "unverified",
        license_or_permission_note: str = "",
    ) -> dict[str, Any]:
        """Persist an initial unvalidated source record linked to a task."""
        auth_status, note = self._validate_auth_inputs(
            authorization_status, license_or_permission_note
        )
        now = utc_now_iso()
        return self._insert_record(
            task_id=task_id,
            source_type=source_type,
            source_value=source_value,
            authorization_status=auth_status,
            license_or_permission_note=note,
            media_metadata_json=None,
            imported_path=None,
            validation_status="pending",
            validation_error=None,
            verified_at=None,
            now=now,
        )

    def _insert_record(
        self,
        *,
        task_id: int | None,
        source_type: str,
        source_value: str,
        authorization_status: str,
        license_or_permission_note: str,
        media_metadata_json: str | None,
        imported_path: str | None,
        validation_status: str,
        validation_error: str | None,
        verified_at: str | None,
        now: str,
    ) -> dict[str, Any]:
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO source_records (
                    task_id, source_type, source_value, authorization_status,
                    license_or_permission_note, media_metadata_json, imported_path,
                    validation_status, validation_error, verified_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    task_id,
                    source_type,
                    source_value,
                    authorization_status,
                    license_or_permission_note,
                    media_metadata_json,
                    imported_path,
                    validation_status,
                    validation_error,
                    verified_at,
                    now,
                    now,
                ),
            )
            record_id = cursor.lastrowid
            row = conn.execute(
                "SELECT * FROM source_records WHERE id = ?;", (record_id,)
            ).fetchone()
        return _row_to_source_dict(row)

    def _update_record(
        self,
        record_id: int,
        *,
        authorization_status: str,
        license_or_permission_note: str,
        media_metadata_json: str | None,
        imported_path: str | None,
        validation_status: str,
        validation_error: str | None,
        verified_at: str | None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE source_records
                SET authorization_status = ?,
                    license_or_permission_note = ?,
                    media_metadata_json = ?,
                    imported_path = ?,
                    validation_status = ?,
                    validation_error = ?,
                    verified_at = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (
                    authorization_status,
                    license_or_permission_note,
                    media_metadata_json,
                    imported_path,
                    validation_status,
                    validation_error,
                    verified_at,
                    now,
                    record_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM source_records WHERE id = ?;", (record_id,)
            ).fetchone()
        return _row_to_source_dict(row)

    def validate_source(
        self,
        *,
        source_type: str,
        source_value: str,
        task_id: int | None = None,
        authorization_status: str = "unverified",
        license_or_permission_note: str = "",
        copy_to_incoming: bool = False,
        check_reachability: bool = True,
        existing_record_id: int | None = None,
    ) -> dict[str, Any]:
        """Validate a local video file or URL and persist the inspection + authorization record."""
        if source_type not in ("local_file", "url", "discovery"):
            raise SourceValidationError("source_type must be 'local_file', 'url', or 'discovery'.")
        if not isinstance(source_value, str) or not source_value.strip():
            raise SourceValidationError("source_value is required and must be a non-empty string.")
        cleaned_value = source_value.strip()
        if len(cleaned_value) > 1000:
            raise SourceValidationError("source_value must not exceed 1000 characters.")

        auth_status, note = self._validate_auth_inputs(
            authorization_status, license_or_permission_note
        )

        if source_type == "url":
            parsed = urlparse(cleaned_value)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or any(c.isspace() for c in cleaned_value):
                raise SourceValidationError("URL must be a valid http:// or https:// address.")

        now = utc_now_iso()
        imported_path: str | None = None
        metadata: dict[str, Any] | None = None
        validation_status = "pending"
        validation_error: str | None = None
        verified_at: str | None = now

        if source_type == "local_file":
            src_path = Path(cleaned_value)
            if not src_path.exists() or not src_path.is_file():
                validation_status = "invalid"
                validation_error = f"Local file not found: {cleaned_value}"
            elif src_path.suffix.lower() not in self.supported_extensions:
                validation_status = "invalid"
                validation_error = (
                    f"Unsupported video extension '{src_path.suffix}'. "
                    f"Allowed: {', '.join(self.supported_extensions)}"
                )
            elif src_path.stat().st_size <= 0:
                validation_status = "invalid"
                validation_error = "Local file is empty (0 bytes)."
            else:
                try:
                    metadata = inspect_video_ffprobe(
                        src_path,
                        ffprobe_bin=self.ffprobe_bin,
                        timeout=self.ffprobe_timeout,
                    )
                    if copy_to_incoming:
                        copied = safe_copy_to_incoming(
                            src_path,
                            self.incoming_dir,
                            min_free_disk_gb=self.min_free_disk_gb,
                        )
                        imported_path = str(copied)
                    validation_status = "valid"
                except (ValueError, RuntimeError) as exc:
                    validation_status = "invalid"
                    validation_error = str(exc)

        elif source_type == "url":
            if check_reachability:
                url_result = check_url_reachability(cleaned_value, timeout=self.url_timeout)
                validation_status = url_result["validation_status"]
                validation_error = url_result["validation_error"]
                metadata = url_result["metadata"]
            else:
                validation_status = "pending"
                verified_at = None
                metadata = {
                    "url": cleaned_value,
                    "reachable": None,
                    "note": "URL syntax valid; reachability check skipped.",
                }

        else:  # discovery
            validation_status = "pending"
            verified_at = None
            metadata = {
                "query": cleaned_value,
                "note": "Automatic content discovery is planned for Phase 7.",
            }

        meta_json = json.dumps(metadata, ensure_ascii=False) if metadata is not None else None

        if existing_record_id is not None:
            return self._update_record(
                existing_record_id,
                authorization_status=auth_status,
                license_or_permission_note=note,
                media_metadata_json=meta_json,
                imported_path=imported_path,
                validation_status=validation_status,
                validation_error=validation_error,
                verified_at=verified_at,
            )

        return self._insert_record(
            task_id=task_id,
            source_type=source_type,
            source_value=cleaned_value,
            authorization_status=auth_status,
            license_or_permission_note=note,
            media_metadata_json=meta_json,
            imported_path=imported_path,
            validation_status=validation_status,
            validation_error=validation_error,
            verified_at=verified_at,
            now=now,
        )

    def update_authorization(
        self,
        source_id: int,
        authorization_status: str,
        license_or_permission_note: str,
    ) -> dict[str, Any]:
        """Update owner authorization status and license/permission note for an existing record."""
        existing = self.get_source(source_id)
        auth_status, note = self._validate_auth_inputs(
            authorization_status, license_or_permission_note
        )
        now = utc_now_iso()
        verified_at = existing["verified_at"] or now
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE source_records
                SET authorization_status = ?,
                    license_or_permission_note = ?,
                    verified_at = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (auth_status, note, verified_at, now, source_id),
            )
            row = conn.execute(
                "SELECT * FROM source_records WHERE id = ?;", (source_id,)
            ).fetchone()
        return _row_to_source_dict(row)

    def get_source(self, source_id: int) -> dict[str, Any]:
        """Fetch a single source record by ID."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_records WHERE id = ?;", (source_id,)
            ).fetchone()
        if row is None:
            raise SourceNotFoundError(f"Source record #{source_id} was not found.")
        return _row_to_source_dict(row)

    def get_source_for_task(self, task_id: int) -> dict[str, Any] | None:
        """Fetch the most recent source record linked to a task, if any."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_records WHERE task_id = ? ORDER BY id DESC LIMIT 1;",
                (task_id,),
            ).fetchone()
        return _row_to_source_dict(row) if row is not None else None

    def list_sources(
        self,
        *,
        task_id: int | None = None,
        authorization_status: str | None = None,
        validation_status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List source records newest-first with optional filters."""
        if limit < 1 or limit > 500:
            raise SourceValidationError("limit must be between 1 and 500.")

        clauses: list[str] = []
        params: list[Any] = []

        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(int(task_id))
        if authorization_status and authorization_status != "all":
            if authorization_status not in VALID_AUTHORIZATION_STATUSES:
                raise SourceValidationError(f"Invalid authorization_status filter '{authorization_status}'.")
            clauses.append("authorization_status = ?")
            params.append(authorization_status)
        if validation_status and validation_status != "all":
            if validation_status not in VALID_VALIDATION_STATUSES:
                raise SourceValidationError(f"Invalid validation_status filter '{validation_status}'.")
            clauses.append("validation_status = ?")
            params.append(validation_status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        query = f"SELECT * FROM source_records {where_sql} ORDER BY id DESC LIMIT ?;"
        with self.db.connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [_row_to_source_dict(r) for r in rows]

    def list_incoming_files(self) -> list[dict[str, Any]]:
        """Return actual files stored in media/incoming."""
        if not self.incoming_dir.exists():
            return []
        items: list[dict[str, Any]] = []
        for entry in sorted(self.incoming_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if entry.is_file():
                stat = entry.stat()
                items.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "size_bytes": stat.st_size,
                        "modified_at": datetime.fromtimestamp(
                            stat.st_mtime, tz=timezone.utc
                        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                )
        return items
