"""Phase 6 Publishing agent: owner approval workflow, safety gates, and YouTube uploads."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import threading
from typing import Any

from engine.db import Database, utc_now_iso
from integrations.youtube import YouTubeClient, YouTubeError

VALID_PRIVACY_STATUSES = ("private", "unlisted", "public")


class PublishValidationError(ValueError):
    """Raised when approval, quality, copyright, or duplicate gates reject publishing."""


class PublishConflictError(RuntimeError):
    """Raised when another heavy processing or upload job is already running."""


class PublishNotFoundError(LookupError):
    """Raised when a requested clip or upload record is not found."""


def _parse_iso_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _row_to_upload_dict(row: Any) -> dict[str, Any]:
    keys = row.keys()
    sched_status = row["schedule_status"] if "schedule_status" in keys else "immediate_when_approved"
    up_status = row["upload_status"]
    app_status = row["approval_status"]
    eff_status = (
        "approved_scheduled"
        if app_status == "approved" and sched_status == "scheduled" and up_status != "uploaded"
        else up_status
    )
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "exported_clip_id": row["exported_clip_id"],
        "approval_status": app_status,
        "approved_at": row["approved_at"],
        "owner_note": row["owner_note"],
        "upload_status": up_status,
        "effective_status": eff_status,
        "privacy_status": row["privacy_status"],
        "scheduled_publish_at": row["scheduled_publish_at"],
        "schedule_status": sched_status,
        "approve_token": row["approve_token"] if "approve_token" in keys else None,
        "reject_token": row["reject_token"] if "reject_token" in keys else None,
        "token_used_at": row["token_used_at"] if "token_used_at" in keys else None,
        "email_sent_at": row["email_sent_at"] if "email_sent_at" in keys else None,
        "youtube_video_id": row["youtube_video_id"],
        "youtube_url": row["youtube_url"],
        "error_message": row["error_message"],
        "uploaded_at": row["uploaded_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class PublishingAgent:
    """Enforces owner approval, copyright, quality, and duplicate-upload gates."""

    def __init__(
        self,
        *,
        db: Database,
        youtube_client: YouTubeClient,
        job_lock: threading.Lock | None = None,
    ) -> None:
        self.db = db
        self.youtube_client = youtube_client
        self._job_lock = job_lock if job_lock is not None else threading.Lock()

    def _get_clip(self, clip_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM exported_clips WHERE id = ?;", (clip_id,)
            ).fetchone()
        if row is None:
            raise PublishNotFoundError(f"Exported clip #{clip_id} was not found.")
        return dict(row)

    def _get_or_create_upload_row(self, clip_id: int, task_id: int) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM youtube_uploads WHERE exported_clip_id = ?;", (clip_id,)
            ).fetchone()
            if row is None:
                task_row = conn.execute(
                    "SELECT scheduled_publish_at, schedule_status FROM tasks WHERE id = ?;",
                    (task_id,),
                ).fetchone()
                sched_at = task_row["scheduled_publish_at"] if task_row else None
                sched_status = task_row["schedule_status"] if task_row else "immediate_when_approved"
                app_tok = secrets.token_urlsafe(24)
                rej_tok = secrets.token_urlsafe(24)
                conn.execute(
                    """
                    INSERT INTO youtube_uploads (
                        task_id, exported_clip_id, approval_status, owner_note,
                        upload_status, privacy_status, scheduled_publish_at, schedule_status,
                        approve_token, reject_token, created_at, updated_at
                    )
                    VALUES (?, ?, 'pending_review', '', 'not_queued', 'private', ?, ?, ?, ?, ?, ?);
                    """,
                    (task_id, clip_id, sched_at, sched_status, app_tok, rej_tok, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM youtube_uploads WHERE exported_clip_id = ?;", (clip_id,)
                ).fetchone()
        return _row_to_upload_dict(row)

    def approve_clip(
        self,
        clip_id: int,
        *,
        privacy_status: str = "private",
        scheduled_publish_at: str | None = None,
        owner_note: str = "",
    ) -> dict[str, Any]:
        """Explicitly approve an exported clip for YouTube publishing."""
        clip = self._get_clip(clip_id)
        if clip["status"] != "completed":
            raise PublishValidationError(
                f"Clip #{clip_id} status is '{clip['status']}'; only completed clips can be approved."
            )

        privacy = (privacy_status or "private").strip().lower()
        if privacy not in VALID_PRIVACY_STATUSES:
            raise PublishValidationError(
                f"privacy_status must be one of: {', '.join(VALID_PRIVACY_STATUSES)}."
            )

        existing = self._get_or_create_upload_row(clip_id, clip["task_id"])
        sched = (scheduled_publish_at if scheduled_publish_at is not None else existing.get("scheduled_publish_at"))
        sched = (sched or "").strip() or None
        schedule_status = "immediate_when_approved"
        if sched is not None:
            try:
                sched_dt = _parse_iso_utc(sched)
            except ValueError as exc:
                raise PublishValidationError(
                    "scheduled_publish_at must be a valid ISO-8601 timestamp (e.g. 2026-12-10T15:00:00Z)."
                ) from exc
            if sched_dt > datetime.now(timezone.utc):
                schedule_status = "scheduled"

        note = (owner_note or "").strip()[:500]
        now = utc_now_iso()
        next_upload_status = (
            existing["upload_status"] if existing["upload_status"] == "uploaded" else "ready"
        )

        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE youtube_uploads
                SET approval_status = 'approved',
                    approved_at = ?,
                    owner_note = ?,
                    upload_status = ?,
                    privacy_status = ?,
                    scheduled_publish_at = ?,
                    schedule_status = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE id = ?;
                """,
                (now, note, next_upload_status, privacy, sched, schedule_status, now, existing["id"]),
            )
            row = conn.execute(
                "SELECT * FROM youtube_uploads WHERE id = ?;", (existing["id"],)
            ).fetchone()
        return _row_to_upload_dict(row)

    def reject_clip(self, clip_id: int, *, owner_note: str = "") -> dict[str, Any]:
        """Explicitly reject an exported clip from publishing."""
        clip = self._get_clip(clip_id)
        existing = self._get_or_create_upload_row(clip_id, clip["task_id"])
        note = (owner_note or "").strip()[:500]
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE youtube_uploads
                SET approval_status = 'rejected',
                    owner_note = ?,
                    upload_status = 'not_queued',
                    updated_at = ?
                WHERE id = ?;
                """,
                (note, now, existing["id"]),
            )
            row = conn.execute(
                "SELECT * FROM youtube_uploads WHERE id = ?;", (existing["id"],)
            ).fetchone()
        return _row_to_upload_dict(row)

    def publish_clip(self, clip_id: int, *, force: bool = False) -> dict[str, Any]:
        """Enforce all safety gates and upload an approved Short to YouTube."""
        clip = self._get_clip(clip_id)
        upload = self._get_or_create_upload_row(clip_id, clip["task_id"])

        # Gate 1: Explicit owner approval
        if upload["approval_status"] != "approved":
            raise PublishValidationError(
                f"Clip #{clip_id} has approval_status='{upload['approval_status']}'. Explicit owner approval is required before publishing."
            )

        # Gate 2: Duplicate upload protection
        if upload["youtube_video_id"] and not force:
            raise PublishValidationError(
                f"Clip #{clip_id} was already uploaded as YouTube video '{upload['youtube_video_id']}'. Pass force=true to re-upload."
            )

        # Gate 3: Quality gate (completed clip on disk, valid dimensions & duration)
        if clip["status"] != "completed":
            raise PublishValidationError(f"Clip #{clip_id} is not completed.")
        video_path = Path(clip["output_path"])
        if not video_path.is_file() or video_path.stat().st_size <= 0:
            raise PublishValidationError(f"Exported video file missing on disk: {video_path}")
        if int(clip["width"]) <= 0 or int(clip["height"]) <= 0 or float(clip["duration_seconds"]) <= 0:
            raise PublishValidationError("Exported clip has invalid dimensions or duration.")

        # Gate 4: Copyright / source authorization & metadata gates
        with self.db.connect() as conn:
            src_row = conn.execute(
                "SELECT authorization_status FROM source_records WHERE task_id = ? ORDER BY id DESC LIMIT 1;",
                (clip["task_id"],),
            ).fetchone()
            meta_row = conn.execute(
                "SELECT * FROM clip_metadata WHERE exported_clip_id = ?;",
                (clip_id,),
            ).fetchone()

        if src_row is None or src_row["authorization_status"] != "authorized":
            raise PublishValidationError(
                "Source authorization is not 'authorized'; publishing is blocked for copyright safety."
            )
        if meta_row is None or not str(meta_row["title"] or "").strip():
            raise PublishValidationError(
                "Clip metadata (title) is required before publishing. Generate or enter metadata first."
            )

        # Gate 5: Sequential lock
        if not self._job_lock.acquire(blocking=False):
            raise PublishConflictError(
                "Another processing or publishing job is currently active. Wait for it to finish."
            )

        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE youtube_uploads SET upload_status = 'uploading', error_message = NULL, updated_at = ? WHERE id = ?;",
                (now, upload["id"]),
            )

        try:
            tags: list[str] = []
            try:
                tags.extend(json.loads(meta_row["keywords_json"] or "[]"))
            except json.JSONDecodeError:
                pass
            description = str(meta_row["description"] or "")
            try:
                hashtags = json.loads(meta_row["hashtags_json"] or "[]")
                if hashtags:
                    description = f"{description}\n\n{' '.join(hashtags)}".strip()
            except json.JSONDecodeError:
                pass

            result = self.youtube_client.upload_video(
                video_path=video_path,
                title=str(meta_row["title"]),
                description=description,
                tags=tags,
                category=str(meta_row["suggested_category"]),
                privacy_status=str(upload["privacy_status"]),
                scheduled_publish_at=upload["scheduled_publish_at"],
            )

            done_now = utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE youtube_uploads
                    SET upload_status = 'uploaded',
                        youtube_video_id = ?,
                        youtube_url = ?,
                        error_message = NULL,
                        uploaded_at = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        result["youtube_video_id"],
                        result["youtube_url"],
                        done_now,
                        done_now,
                        upload["id"],
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM youtube_uploads WHERE id = ?;", (upload["id"],)
                ).fetchone()
            return _row_to_upload_dict(row)

        except Exception as exc:
            err_msg = str(exc)
            fail_now = utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE youtube_uploads
                    SET upload_status = 'failed',
                        error_message = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (err_msg, fail_now, upload["id"]),
                )
            raise
        finally:
            self._job_lock.release()

    def list_publishing_items(self) -> list[dict[str, Any]]:
        """List all completed exported clips with their metadata and publishing/approval status."""
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.id AS clip_id,
                    c.task_id,
                    c.output_path,
                    c.thumbnail_path,
                    c.duration_seconds,
                    c.width,
                    c.height,
                    c.file_size_bytes,
                    c.status AS clip_status,
                    t.title AS task_title,
                    t.niche,
                    m.title AS meta_title,
                    m.description AS meta_description,
                    m.hashtags_json AS meta_hashtags_json,
                    m.suggested_category,
                    u.id AS upload_id,
                    COALESCE(u.approval_status, 'pending_review') AS approval_status,
                    u.approved_at,
                    COALESCE(u.owner_note, '') AS owner_note,
                    COALESCE(u.upload_status, 'not_queued') AS upload_status,
                    COALESCE(u.privacy_status, 'private') AS privacy_status,
                    u.scheduled_publish_at,
                    COALESCE(u.schedule_status, 'immediate_when_approved') AS schedule_status,
                    u.approve_token,
                    u.reject_token,
                    u.token_used_at,
                    u.email_sent_at,
                    u.youtube_video_id,
                    u.youtube_url,
                    u.error_message,
                    u.uploaded_at
                FROM exported_clips c
                JOIN tasks t ON t.id = c.task_id
                LEFT JOIN clip_metadata m ON m.exported_clip_id = c.id
                LEFT JOIN youtube_uploads u ON u.exported_clip_id = c.id
                WHERE c.status = 'completed'
                ORDER BY c.id DESC;
                """
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            out_path = Path(r["output_path"]) if r["output_path"] else None
            thumb_path = Path(r["thumbnail_path"]) if r["thumbnail_path"] else None
            items.append(
                {
                    "upload_id": r["upload_id"],
                    "clip_id": r["clip_id"],
                    "task_id": r["task_id"],
                    "task_title": r["task_title"],
                    "niche": r["niche"],
                    "output_filename": out_path.name if out_path else None,
                    "thumbnail_filename": thumb_path.name if thumb_path else None,
                    "duration_seconds": r["duration_seconds"],
                    "width": r["width"],
                    "height": r["height"],
                    "meta_title": r["meta_title"],
                    "meta_description": r["meta_description"],
                    "meta_hashtags": json.loads(r["meta_hashtags_json"] or "[]") if r["meta_hashtags_json"] else [],
                    "suggested_category": r["suggested_category"],
                    "approval_status": r["approval_status"],
                    "approved_at": r["approved_at"],
                    "owner_note": r["owner_note"],
                    "upload_status": r["upload_status"],
                    "effective_status": (
                        "approved_scheduled"
                        if r["approval_status"] == "approved"
                        and r["schedule_status"] == "scheduled"
                        and r["upload_status"] != "uploaded"
                        else r["upload_status"]
                    ),
                    "privacy_status": r["privacy_status"],
                    "scheduled_publish_at": r["scheduled_publish_at"],
                    "schedule_status": r["schedule_status"],
                    "approve_token": r["approve_token"],
                    "reject_token": r["reject_token"],
                    "token_used_at": r["token_used_at"],
                    "email_sent_at": r["email_sent_at"],
                    "youtube_video_id": r["youtube_video_id"],
                    "youtube_url": r["youtube_url"],
                    "error_message": r["error_message"],
                    "uploaded_at": r["uploaded_at"],
                }
            )
        return items

    def run_scheduled_uploads(self, now_iso: str | None = None) -> dict[str, Any]:
        """Upload approved clips whose scheduled_publish_at is due (or not set)."""
        now_dt = _parse_iso_utc(now_iso) if now_iso else datetime.now(timezone.utc)
        try:
            creds = self.youtube_client._load_credentials()
        except Exception:
            creds = None
        if creds is None:
            return {
                "checked": 0,
                "uploaded": 0,
                "still_scheduled": 0,
                "failed": 0,
                "note": "YouTube account not connected; scheduler skipped.",
                "results": [],
            }

        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT exported_clip_id, scheduled_publish_at
                FROM youtube_uploads
                WHERE approval_status = 'approved'
                  AND upload_status IN ('ready', 'failed')
                  AND youtube_video_id IS NULL
                ORDER BY id ASC;
                """
            ).fetchall()

        uploaded = 0
        still_scheduled = 0
        failed = 0
        results: list[dict[str, Any]] = []

        for r in rows:
            cid = int(r["exported_clip_id"])
            sched = r["scheduled_publish_at"]
            if sched:
                try:
                    if _parse_iso_utc(sched) > now_dt:
                        still_scheduled += 1
                        continue
                except ValueError:
                    pass
            try:
                up = self.publish_clip(cid)
                uploaded += 1
                results.append({"clip_id": cid, "status": "uploaded", "video_id": up["youtube_video_id"]})
            except Exception as exc:
                failed += 1
                results.append({"clip_id": cid, "status": "failed", "error": str(exc)})

        return {
            "checked": len(rows),
            "uploaded": uploaded,
            "still_scheduled": still_scheduled,
            "failed": failed,
            "note": f"Scheduler checked {len(rows)} approved item(s): {uploaded} uploaded, {still_scheduled} waiting, {failed} failed.",
            "results": results,
        }

    def process_approval_token(self, token: str, action: str) -> dict[str, Any]:
        """Validate a one-time email approval/rejection token and update DB state."""
        cleaned_token = (token or "").strip()
        cleaned_action = (action or "").strip().lower()
        if not cleaned_token or cleaned_action not in ("approve", "reject"):
            raise PublishValidationError("Valid token and action ('approve' or 'reject') are required.")

        col = "approve_token" if cleaned_action == "approve" else "reject_token"
        with self.db.connect() as conn:
            row = conn.execute(
                f"SELECT * FROM youtube_uploads WHERE {col} = ?;", (cleaned_token,)
            ).fetchone()
        if row is None:
            raise PublishValidationError("Invalid or unknown approval token.")
        if row["token_used_at"] is not None:
            raise PublishValidationError("This approval link has already been used.")

        clip_id = int(row["exported_clip_id"])
        if cleaned_action == "approve":
            updated = self.approve_clip(
                clip_id,
                privacy_status=str(row["privacy_status"] or "private"),
                scheduled_publish_at=row["scheduled_publish_at"],
                owner_note="Approved via email link",
            )
        else:
            updated = self.reject_clip(clip_id, owner_note="Rejected via email link")

        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE youtube_uploads SET token_used_at = ?, updated_at = ? WHERE id = ?;",
                (now, now, updated["id"]),
            )
            final_row = conn.execute(
                "SELECT * FROM youtube_uploads WHERE id = ?;", (updated["id"],)
            ).fetchone()
        return _row_to_upload_dict(final_row)
