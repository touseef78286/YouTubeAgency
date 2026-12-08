"""Task validation, persistence, and lifecycle queue management."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from engine.db import Database, utc_now_iso

VALID_SOURCE_TYPES = ("url", "local_file", "discovery")
VALID_STATUSES = ("queued", "processing", "paused", "completed", "failed", "cancelled")

TRANSITION_RULES: dict[str, tuple[tuple[str, ...], str]] = {
    "pause": (("queued",), "paused"),
    "resume": (("paused",), "queued"),
    "cancel": (("queued", "paused", "processing"), "cancelled"),
    "retry": (("failed", "cancelled"), "queued"),
}


class TaskValidationError(ValueError):
    """Raised when task input parameters fail validation."""


class TaskTransitionError(ValueError):
    """Raised when a task state transition is invalid for its current status."""


class TaskNotFoundError(LookupError):
    """Raised when a requested task ID does not exist."""


def _row_to_dict(row: Any) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "title": row["title"],
        "instruction": row["instruction"],
        "source_type": row["source_type"],
        "source_input": row["source_input"],
        "niche": row["niche"],
        "requested_shorts": row["requested_shorts"],
        "status": row["status"],
        "progress": row["progress"],
        "error_message": row["error_message"],
        "scheduled_publish_at": row["scheduled_publish_at"] if "scheduled_publish_at" in keys else None,
        "schedule_status": row["schedule_status"] if "schedule_status" in keys else "immediate_when_approved",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _derive_title(instruction: str, max_len: int = 72) -> str:
    collapsed = " ".join(instruction.split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


class TaskQueue:
    """Manages task validation, creation, queries, and state transitions in SQLite."""

    def __init__(
        self,
        db: Database,
        allowed_niches: list[str],
        max_shorts_per_task: int = 10,
    ) -> None:
        self.db = db
        self.allowed_niches = list(allowed_niches)
        self.max_shorts_per_task = int(max_shorts_per_task)

    def validate_create_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and normalize a task creation payload."""
        if not isinstance(payload, dict):
            raise TaskValidationError("Request payload must be a JSON object.")

        raw_instruction = payload.get("instruction")
        if not isinstance(raw_instruction, str) or not raw_instruction.strip():
            raise TaskValidationError("Instruction is required and must be a non-empty string.")
        instruction = raw_instruction.strip()
        if len(instruction) > 2000:
            raise TaskValidationError("Instruction must not exceed 2000 characters.")

        raw_title = payload.get("title")
        if raw_title is None or (isinstance(raw_title, str) and not raw_title.strip()):
            title = _derive_title(instruction)
        elif isinstance(raw_title, str):
            title = " ".join(raw_title.strip().split())
            if len(title) > 120:
                raise TaskValidationError("Title must not exceed 120 characters.")
        else:
            raise TaskValidationError("Title must be a string.")

        source_type = payload.get("source_type")
        if not isinstance(source_type, str) or source_type not in VALID_SOURCE_TYPES:
            raise TaskValidationError(
                f"source_type must be one of: {', '.join(VALID_SOURCE_TYPES)}."
            )

        raw_source_input = payload.get("source_input")
        if raw_source_input is None:
            source_input = ""
        elif isinstance(raw_source_input, str):
            source_input = raw_source_input.strip()
        else:
            raise TaskValidationError("source_input must be a string.")

        if source_type == "discovery" and not source_input:
            source_input = instruction
        elif not source_input:
            raise TaskValidationError(f"source_input is required when source_type is '{source_type}'.")

        if len(source_input) > 1000:
            raise TaskValidationError("source_input must not exceed 1000 characters.")

        if source_type == "url":
            parsed = urlparse(source_input)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise TaskValidationError("URL source_input must be a valid http:// or https:// URL.")

        niche = payload.get("niche")
        if not isinstance(niche, str) or niche not in self.allowed_niches:
            raise TaskValidationError("Selected niche is not in the configured allowed niches list.")

        raw_shorts = payload.get("requested_shorts", 3)
        if isinstance(raw_shorts, bool):
            raise TaskValidationError("requested_shorts must be an integer.")
        try:
            requested_shorts = int(raw_shorts)
        except (TypeError, ValueError) as exc:
            raise TaskValidationError("requested_shorts must be an integer.") from exc

        if requested_shorts < 1 or requested_shorts > self.max_shorts_per_task:
            raise TaskValidationError(
                f"requested_shorts must be between 1 and {self.max_shorts_per_task}."
            )

        raw_sched = payload.get("scheduled_publish_at")
        scheduled_publish_at: str | None = None
        schedule_status = "immediate_when_approved"
        if isinstance(raw_sched, str) and raw_sched.strip():
            sched_str = raw_sched.strip()
            try:
                datetime.fromisoformat(sched_str.replace("Z", "+00:00"))
            except ValueError as exc:
                raise TaskValidationError(
                    "scheduled_publish_at must be a valid ISO-8601 datetime."
                ) from exc
            scheduled_publish_at = sched_str
            schedule_status = "scheduled"

        return {
            "title": title,
            "instruction": instruction,
            "source_type": source_type,
            "source_input": source_input,
            "niche": niche,
            "requested_shorts": requested_shorts,
            "scheduled_publish_at": scheduled_publish_at,
            "schedule_status": schedule_status,
        }

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist a new queued task."""
        cleaned = self.validate_create_payload(payload)
        now = utc_now_iso()
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO tasks (
                    title, instruction, source_type, source_input,
                    niche, requested_shorts, status, progress, error_message,
                    scheduled_publish_at, schedule_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, NULL, ?, ?, ?, ?);
                """,
                (
                    cleaned["title"],
                    cleaned["instruction"],
                    cleaned["source_type"],
                    cleaned["source_input"],
                    cleaned["niche"],
                    cleaned["requested_shorts"],
                    cleaned["scheduled_publish_at"],
                    cleaned["schedule_status"],
                    now,
                    now,
                ),
            )
            task_id = cursor.lastrowid
            row = conn.execute("SELECT * FROM tasks WHERE id = ?;", (task_id,)).fetchone()
        return _row_to_dict(row)

    def get_task(self, task_id: int) -> dict[str, Any]:
        """Fetch a single task by ID or raise TaskNotFoundError."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?;", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFoundError(f"Task #{task_id} was not found.")
        return _row_to_dict(row)

    def list_tasks(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Return tasks ordered newest-first, optionally filtered by status."""
        if limit < 1 or limit > 500:
            raise TaskValidationError("limit must be between 1 and 500.")

        params: list[Any] = []
        where_clause = ""
        if status and status != "all":
            if status not in VALID_STATUSES:
                raise TaskValidationError(f"Invalid status filter '{status}'.")
            where_clause = "WHERE status = ?"
            params.append(status)

        params.append(limit)
        query = f"SELECT * FROM tasks {where_clause} ORDER BY id DESC LIMIT ?;"
        with self.db.connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [_row_to_dict(r) for r in rows]

    def transition_task(self, task_id: int, action: str) -> dict[str, Any]:
        """Apply a validated lifecycle action (pause, resume, cancel, retry) to a task."""
        if action not in TRANSITION_RULES:
            raise TaskValidationError(f"Unsupported task action '{action}'.")

        allowed_from, target_status = TRANSITION_RULES[action]
        now = utc_now_iso()

        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?;", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFoundError(f"Task #{task_id} was not found.")

            current_status = row["status"]
            if current_status not in allowed_from:
                raise TaskTransitionError(
                    f"Cannot {action} task #{task_id} while status is '{current_status}'."
                )

            if action == "retry":
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, progress = 0, error_message = NULL, updated_at = ?
                    WHERE id = ?;
                    """,
                    (target_status, now, task_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (target_status, now, task_id),
                )

            updated = conn.execute("SELECT * FROM tasks WHERE id = ?;", (task_id,)).fetchone()

        return _row_to_dict(updated)

    def get_overview_counts(self) -> dict[str, int]:
        """Compute exact task counts from SQLite grouped by status."""
        counts = {status: 0 for status in VALID_STATUSES}
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status;"
            ).fetchall()
            pub_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM youtube_uploads WHERE upload_status = 'uploaded';"
            ).fetchone()
        for row in rows:
            status = row["status"]
            if status in counts:
                counts[status] = int(row["cnt"])

        total = sum(counts.values())
        return {
            "total": total,
            "queued": counts["queued"],
            "processing": counts["processing"],
            "paused": counts["paused"],
            "completed": counts["completed"],
            "failed": counts["failed"],
            "cancelled": counts["cancelled"],
            "published": int(pub_row["cnt"]) if pub_row else 0,
        }
