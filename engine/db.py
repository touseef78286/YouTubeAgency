"""SQLite persistence layer for YouTubeAgency."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Iterator


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    instruction TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('url', 'local_file', 'discovery')),
    source_input TEXT NOT NULL,
    niche TEXT NOT NULL,
    requested_shorts INTEGER NOT NULL CHECK(requested_shorts >= 1),
    status TEXT NOT NULL CHECK(status IN ('queued', 'processing', 'paused', 'completed', 'failed', 'cancelled')),
    progress INTEGER NOT NULL DEFAULT 0 CHECK(progress >= 0 AND progress <= 100),
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NULL REFERENCES tasks(id) ON DELETE SET NULL,
    level TEXT NOT NULL CHECK(level IN ('INFO', 'WARNING', 'ERROR')),
    component TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_created_at ON activity_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_level ON activity_logs(level);
CREATE INDEX IF NOT EXISTS idx_logs_task_id ON activity_logs(task_id);

CREATE TABLE IF NOT EXISTS source_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NULL REFERENCES tasks(id) ON DELETE SET NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('url', 'local_file', 'discovery')),
    source_value TEXT NOT NULL,
    authorization_status TEXT NOT NULL CHECK(authorization_status IN ('pending', 'authorized', 'rejected', 'unverified')),
    license_or_permission_note TEXT NOT NULL DEFAULT '',
    media_metadata_json TEXT,
    imported_path TEXT,
    validation_status TEXT NOT NULL CHECK(validation_status IN ('pending', 'valid', 'invalid', 'unreachable', 'rejected')),
    validation_error TEXT,
    verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sources_task_id ON source_records(task_id);
CREATE INDEX IF NOT EXISTS idx_sources_auth_status ON source_records(authorization_status);
CREATE INDEX IF NOT EXISTS idx_sources_val_status ON source_records(validation_status);

CREATE TABLE IF NOT EXISTS analysis_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    source_id INTEGER NULL REFERENCES source_records(id) ON DELETE SET NULL,
    model_name TEXT NOT NULL,
    language TEXT,
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'failed')),
    full_text TEXT NOT NULL DEFAULT '',
    segments_json TEXT,
    duration_seconds REAL,
    error_message TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS candidate_moments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    analysis_id INTEGER NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
    start_seconds REAL NOT NULL,
    end_seconds REAL NOT NULL,
    duration_seconds REAL NOT NULL,
    excerpt TEXT NOT NULL,
    score REAL NOT NULL,
    selection_reason TEXT NOT NULL,
    selected_flag INTEGER NOT NULL DEFAULT 0 CHECK(selected_flag IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_analysis_task_id ON analysis_runs(task_id);
CREATE INDEX IF NOT EXISTS idx_analysis_status ON analysis_runs(status);
CREATE INDEX IF NOT EXISTS idx_moments_task_id ON candidate_moments(task_id);
CREATE INDEX IF NOT EXISTS idx_moments_analysis_id ON candidate_moments(analysis_id);

CREATE TABLE IF NOT EXISTS exported_clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    candidate_moment_id INTEGER NOT NULL REFERENCES candidate_moments(id) ON DELETE CASCADE,
    output_path TEXT NOT NULL,
    thumbnail_path TEXT,
    srt_path TEXT,
    duration_seconds REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    file_size_bytes INTEGER NOT NULL DEFAULT 0,
    captions_enabled INTEGER NOT NULL DEFAULT 1 CHECK(captions_enabled IN (0, 1)),
    status TEXT NOT NULL CHECK(status IN ('rendering', 'completed', 'failed')),
    error_message TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_clips_task_id ON exported_clips(task_id);
CREATE INDEX IF NOT EXISTS idx_clips_moment_id ON exported_clips(candidate_moment_id);
CREATE INDEX IF NOT EXISTS idx_clips_status ON exported_clips(status);

CREATE TABLE IF NOT EXISTS clip_metadata (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    exported_clip_id INTEGER NULL REFERENCES exported_clips(id) ON DELETE CASCADE,
    candidate_moment_id INTEGER NOT NULL REFERENCES candidate_moments(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    hashtags_json TEXT NOT NULL,
    keywords_json TEXT NOT NULL,
    suggested_category TEXT NOT NULL,
    pinned_comment TEXT NOT NULL DEFAULT '',
    model_used TEXT NOT NULL,
    owner_edited_flag INTEGER NOT NULL DEFAULT 0 CHECK(owner_edited_flag IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_metadata_task_id ON clip_metadata(task_id);
CREATE INDEX IF NOT EXISTS idx_metadata_moment_id ON clip_metadata(candidate_moment_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_metadata_clip_id ON clip_metadata(exported_clip_id) WHERE exported_clip_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS youtube_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    exported_clip_id INTEGER NOT NULL REFERENCES exported_clips(id) ON DELETE CASCADE,
    approval_status TEXT NOT NULL DEFAULT 'pending_review' CHECK(approval_status IN ('pending_review', 'approved', 'rejected')),
    approved_at TEXT,
    owner_note TEXT NOT NULL DEFAULT '',
    upload_status TEXT NOT NULL DEFAULT 'not_queued' CHECK(upload_status IN ('not_queued', 'ready', 'uploading', 'uploaded', 'failed')),
    privacy_status TEXT NOT NULL DEFAULT 'private' CHECK(privacy_status IN ('private', 'unlisted', 'public')),
    scheduled_publish_at TEXT,
    youtube_video_id TEXT,
    youtube_url TEXT,
    error_message TEXT,
    uploaded_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_uploads_clip_id ON youtube_uploads(exported_clip_id);
CREATE INDEX IF NOT EXISTS idx_uploads_approval ON youtube_uploads(approval_status);
CREATE INDEX IF NOT EXISTS idx_uploads_status ON youtube_uploads(upload_status);

CREATE TABLE IF NOT EXISTS approved_creators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    channel_or_creator_name TEXT NOT NULL,
    channel_url_or_id TEXT NOT NULL,
    permission_type TEXT NOT NULL,
    permission_note TEXT NOT NULL,
    active_flag INTEGER NOT NULL DEFAULT 1 CHECK(active_flag IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovery_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,
    niche TEXT NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('youtube_cc', 'archive_org', 'approved_creator')),
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    source_url TEXT NOT NULL,
    duration_seconds REAL NOT NULL DEFAULT 0,
    license_type TEXT NOT NULL,
    attribution_text TEXT NOT NULL DEFAULT '',
    relevance_score REAL NOT NULL DEFAULT 0,
    review_status TEXT NOT NULL DEFAULT 'candidate' CHECK(review_status IN ('candidate', 'promoted', 'dismissed')),
    imported_task_id INTEGER NULL REFERENCES tasks(id) ON DELETE SET NULL,
    raw_summary_json TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_discovery_provider_ext ON discovery_results(provider, external_id);
CREATE INDEX IF NOT EXISTS idx_discovery_status ON discovery_results(review_status);
CREATE INDEX IF NOT EXISTS idx_discovery_niche ON discovery_results(niche);

CREATE TABLE IF NOT EXISTS video_analytics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exported_clip_id INTEGER NOT NULL REFERENCES exported_clips(id) ON DELETE CASCADE,
    youtube_video_id TEXT NOT NULL,
    view_count INTEGER NOT NULL DEFAULT 0,
    like_count INTEGER NOT NULL DEFAULT 0,
    comment_count INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL,
    raw_stats_json TEXT
);

CREATE TABLE IF NOT EXISTS optimization_recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    recommendation_text TEXT NOT NULL,
    supporting_metrics_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_analytics_clip_id ON video_analytics(exported_clip_id);
CREATE INDEX IF NOT EXISTS idx_analytics_fetched_at ON video_analytics(fetched_at DESC);
"""


class Database:
    """Lightweight SQLite database wrapper for local persistence."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection with foreign keys enabled and automatic cleanup."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create required database tables, indexes, and idempotent column migrations."""
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(SCHEMA_SQL)
            self._migrate_candidate_moments(conn)
            self._migrate_schedule_and_approvals(conn)

    @staticmethod
    def _migrate_schedule_and_approvals(conn: sqlite3.Connection) -> None:
        task_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(tasks);").fetchall()
        }
        for col_name, ddl in (
            ("scheduled_publish_at", "ALTER TABLE tasks ADD COLUMN scheduled_publish_at TEXT;"),
            ("schedule_status", "ALTER TABLE tasks ADD COLUMN schedule_status TEXT NOT NULL DEFAULT 'immediate_when_approved';"),
        ):
            if col_name not in task_cols:
                conn.execute(ddl)

        upload_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(youtube_uploads);").fetchall()
        }
        for col_name, ddl in (
            ("schedule_status", "ALTER TABLE youtube_uploads ADD COLUMN schedule_status TEXT NOT NULL DEFAULT 'immediate_when_approved';"),
            ("approve_token", "ALTER TABLE youtube_uploads ADD COLUMN approve_token TEXT;"),
            ("reject_token", "ALTER TABLE youtube_uploads ADD COLUMN reject_token TEXT;"),
            ("token_used_at", "ALTER TABLE youtube_uploads ADD COLUMN token_used_at TEXT;"),
            ("email_sent_at", "ALTER TABLE youtube_uploads ADD COLUMN email_sent_at TEXT;"),
        ):
            if col_name not in upload_cols:
                conn.execute(ddl)

    @staticmethod
    def _migrate_candidate_moments(conn: sqlite3.Connection) -> None:
        existing_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(candidate_moments);").fetchall()
        }
        migrations = (
            ("ai_score", "ALTER TABLE candidate_moments ADD COLUMN ai_score REAL;"),
            ("ai_rationale", "ALTER TABLE candidate_moments ADD COLUMN ai_rationale TEXT;"),
            ("ai_model", "ALTER TABLE candidate_moments ADD COLUMN ai_model TEXT;"),
            ("ai_ranked_at", "ALTER TABLE candidate_moments ADD COLUMN ai_ranked_at TEXT;"),
        )
        for col_name, ddl in migrations:
            if col_name not in existing_cols:
                conn.execute(ddl)

    def health_check(self) -> bool:
        """Verify database connectivity with a trivial query."""
        with self.connect() as conn:
            row = conn.execute("SELECT 1 AS ok;").fetchone()
            return bool(row and row["ok"] == 1)
