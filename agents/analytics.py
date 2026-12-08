"""Phase 8 Analytics & Optimization agent: real YouTube stats sync and pipeline insights."""

from __future__ import annotations

import json
from typing import Any

from engine.db import Database, utc_now_iso
from integrations.youtube import YouTubeClient


class AnalyticsValidationError(ValueError):
    """Raised when analytics parameters fail validation."""


class AnalyticsNotFoundError(LookupError):
    """Raised when a requested clip or uploaded video is not found."""


def _duration_bucket(seconds: float) -> str:
    if seconds < 25.0:
        return "<25s"
    if seconds <= 40.0:
        return "25-40s"
    return ">40s"


class AnalyticsAgent:
    """Collects real YouTube statistics and builds data-grounded optimization insights."""

    def __init__(self, *, db: Database, youtube_client: YouTubeClient) -> None:
        self.db = db
        self.youtube_client = youtube_client

    def sync_youtube_analytics(self, clip_id: int | None = None) -> dict[str, Any]:
        """Fetch live statistics for uploaded clips via YouTube Data API v3."""
        with self.db.connect() as conn:
            if clip_id is not None:
                rows = conn.execute(
                    """
                    SELECT exported_clip_id, youtube_video_id
                    FROM youtube_uploads
                    WHERE exported_clip_id = ? AND upload_status = 'uploaded' AND youtube_video_id IS NOT NULL;
                    """,
                    (int(clip_id),),
                ).fetchall()
                if not rows:
                    raise AnalyticsNotFoundError(
                        f"Clip #{clip_id} has not been uploaded to YouTube yet."
                    )
            else:
                rows = conn.execute(
                    """
                    SELECT exported_clip_id, youtube_video_id
                    FROM youtube_uploads
                    WHERE upload_status = 'uploaded' AND youtube_video_id IS NOT NULL
                    ORDER BY id DESC;
                    """
                ).fetchall()

        if not rows:
            return {
                "synced_count": 0,
                "snapshots": [],
                "note": "No uploaded YouTube videos to sync.",
            }

        creds = self.youtube_client._load_credentials()
        if creds is None:
            return {
                "synced_count": 0,
                "snapshots": [],
                "note": "YouTube account is not connected. Connect in Publishing Center to sync live statistics.",
            }

        vid_to_clip = {str(r["youtube_video_id"]): int(r["exported_clip_id"]) for r in rows}
        video_ids = list(vid_to_clip.keys())
        service = self.youtube_client._build_service(creds)

        now = utc_now_iso()
        snapshots: list[dict[str, Any]] = []

        for i in range(0, len(video_ids), 50):
            batch = video_ids[i : i + 50]
            resp = (
                service.videos()
                .list(part="statistics,snippet,contentDetails", id=",".join(batch))
                .execute()
            )
            for item in resp.get("items") or []:
                vid = str(item.get("id") or "")
                cid = vid_to_clip.get(vid)
                if cid is None:
                    continue
                stats = item.get("statistics") or {}
                views = int(stats.get("viewCount") or 0)
                likes = int(stats.get("likeCount") or 0)
                comments = int(stats.get("commentCount") or 0)
                raw_json = json.dumps(stats, ensure_ascii=False)

                with self.db.connect() as conn:
                    cursor = conn.execute(
                        """
                        INSERT INTO video_analytics (
                            exported_clip_id, youtube_video_id,
                            view_count, like_count, comment_count,
                            fetched_at, raw_stats_json
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (cid, vid, views, likes, comments, now, raw_json),
                    )
                    snap_id = int(cursor.lastrowid)

                snapshots.append(
                    {
                        "id": snap_id,
                        "exported_clip_id": cid,
                        "youtube_video_id": vid,
                        "view_count": views,
                        "like_count": likes,
                        "comment_count": comments,
                        "fetched_at": now,
                    }
                )

        return {
            "synced_count": len(snapshots),
            "snapshots": snapshots,
            "note": f"Synced {len(snapshots)} video(s) from YouTube Data API v3.",
        }

    def build_analytics_summary(self) -> dict[str, Any]:
        """Aggregate real pipeline counts, latest YouTube stats, and niche/duration breakdowns."""
        with self.db.connect() as conn:
            task_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_tasks,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_tasks,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_tasks
                FROM tasks;
                """
            ).fetchone()

            clip_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_clips,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_clips
                FROM exported_clips;
                """
            ).fetchone()

            pub_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM youtube_uploads WHERE upload_status = 'uploaded';"
            ).fetchone()

            latest_rows = conn.execute(
                """
                SELECT va.*, t.niche, c.duration_seconds, m.title AS meta_title
                FROM video_analytics va
                JOIN (
                    SELECT exported_clip_id, MAX(id) AS max_id
                    FROM video_analytics
                    GROUP BY exported_clip_id
                ) latest ON latest.max_id = va.id
                JOIN exported_clips c ON c.id = va.exported_clip_id
                JOIN tasks t ON t.id = c.task_id
                LEFT JOIN clip_metadata m ON m.exported_clip_id = c.id
                ORDER BY va.view_count DESC, va.id DESC;
                """
            ).fetchall()

            niche_rows = conn.execute(
                """
                SELECT
                    t.niche,
                    COUNT(DISTINCT t.id) AS tasks_count,
                    COUNT(DISTINCT CASE WHEN c.status = 'completed' THEN c.id END) AS clips_count,
                    COUNT(DISTINCT CASE WHEN u.upload_status = 'uploaded' THEN u.id END) AS published_count
                FROM tasks t
                LEFT JOIN exported_clips c ON c.task_id = t.id
                LEFT JOIN youtube_uploads u ON u.exported_clip_id = c.id
                GROUP BY t.niche
                ORDER BY published_count DESC, clips_count DESC, tasks_count DESC;
                """
            ).fetchall()

            clip_dur_rows = conn.execute(
                """
                SELECT c.id, c.duration_seconds
                FROM exported_clips c
                WHERE c.status = 'completed';
                """
            ).fetchall()

            rec_rows = conn.execute(
                "SELECT * FROM optimization_recommendations ORDER BY id DESC LIMIT 20;"
            ).fetchall()

        latest_by_clip = {int(r["exported_clip_id"]): dict(r) for r in latest_rows}
        total_views = sum(int(r["view_count"]) for r in latest_rows)
        total_likes = sum(int(r["like_count"]) for r in latest_rows)
        total_comments = sum(int(r["comment_count"]) for r in latest_rows)

        niche_stats: dict[str, dict[str, int]] = {}
        for r in niche_rows:
            niche_stats[r["niche"]] = {
                "niche": r["niche"],
                "tasks_count": int(r["tasks_count"] or 0),
                "clips_count": int(r["clips_count"] or 0),
                "published_count": int(r["published_count"] or 0),
                "views": 0,
                "likes": 0,
                "comments": 0,
            }
        for r in latest_rows:
            ns = niche_stats.get(r["niche"])
            if ns:
                ns["views"] += int(r["view_count"])
                ns["likes"] += int(r["like_count"])
                ns["comments"] += int(r["comment_count"])

        buckets: dict[str, dict[str, int]] = {
            "<25s": {"bucket": "<25s", "clips_count": 0, "views": 0, "likes": 0},
            "25-40s": {"bucket": "25-40s", "clips_count": 0, "views": 0, "likes": 0},
            ">40s": {"bucket": ">40s", "clips_count": 0, "views": 0, "likes": 0},
        }
        for cr in clip_dur_rows:
            b = _duration_bucket(float(cr["duration_seconds"] or 0.0))
            buckets[b]["clips_count"] += 1
            snap = latest_by_clip.get(int(cr["id"]))
            if snap:
                buckets[b]["views"] += int(snap["view_count"])
                buckets[b]["likes"] += int(snap["like_count"])

        recommendations = [
            {
                "id": r["id"],
                "scope_type": r["scope_type"],
                "scope_key": r["scope_key"],
                "recommendation_text": r["recommendation_text"],
                "supporting_metrics": json.loads(r["supporting_metrics_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in rec_rows
        ]

        latest_snapshots = [
            {
                "exported_clip_id": int(r["exported_clip_id"]),
                "youtube_video_id": r["youtube_video_id"],
                "meta_title": r["meta_title"],
                "niche": r["niche"],
                "duration_seconds": r["duration_seconds"],
                "view_count": int(r["view_count"]),
                "like_count": int(r["like_count"]),
                "comment_count": int(r["comment_count"]),
                "fetched_at": r["fetched_at"],
            }
            for r in latest_rows
        ]

        return {
            "summary": {
                "total_tasks": int(task_counts["total_tasks"] or 0),
                "completed_tasks": int(task_counts["completed_tasks"] or 0),
                "failed_tasks": int(task_counts["failed_tasks"] or 0),
                "completed_clips": int(clip_counts["completed_clips"] or 0),
                "published_videos": int(pub_count["cnt"] or 0),
                "total_views": total_views,
                "total_likes": total_likes,
                "total_comments": total_comments,
            },
            "by_niche": list(niche_stats.values()),
            "by_duration": list(buckets.values()),
            "latest_snapshots": latest_snapshots,
            "recommendations": recommendations,
        }

    def generate_optimization_insights(self) -> list[dict[str, Any]]:
        """Generate deterministic, data-grounded recommendations from real pipeline & stats data."""
        data = self.build_analytics_summary()
        s = data["summary"]
        by_niche = data["by_niche"]
        by_duration = data["by_duration"]

        recs: list[tuple[str, str, str, dict[str, Any]]] = []

        if s["total_tasks"] == 0:
            recs.append(
                (
                    "pipeline",
                    "getting_started",
                    "No tasks recorded yet. Create a task from a local video or permitted discovery source to begin collecting real performance data.",
                    {"total_tasks": 0},
                )
            )
        else:
            if s["failed_tasks"] > 0:
                recs.append(
                    (
                        "reliability",
                        "failed_tasks",
                        f"{s['failed_tasks']} task(s) failed. Review Activity Logs and source validation errors before retrying.",
                        {"failed_tasks": s["failed_tasks"], "total_tasks": s["total_tasks"]},
                    )
                )

            if by_niche:
                top_niche = max(by_niche, key=lambda n: (n["views"], n["published_count"], n["clips_count"]))
                if top_niche["views"] > 0:
                    recs.append(
                        (
                            "niche",
                            top_niche["niche"],
                            f"'{top_niche['niche']}' currently leads with {top_niche['views']} total views across {top_niche['published_count']} published Short(s).",
                            top_niche,
                        )
                    )
                elif top_niche["clips_count"] > 0:
                    recs.append(
                        (
                            "niche",
                            top_niche["niche"],
                            f"'{top_niche['niche']}' has {top_niche['clips_count']} rendered Short(s). Publish and sync YouTube analytics to measure real viewer engagement.",
                            top_niche,
                        )
                    )

            non_empty_buckets = [b for b in by_duration if b["clips_count"] > 0]
            if non_empty_buckets:
                best_b = max(non_empty_buckets, key=lambda b: (b["views"], b["clips_count"]))
                if best_b["views"] > 0:
                    recs.append(
                        (
                            "duration",
                            best_b["bucket"],
                            f"Shorts in the {best_b['bucket']} duration bucket have the highest observed views ({best_b['views']} views across {best_b['clips_count']} clip(s)).",
                            best_b,
                        )
                    )
                else:
                    recs.append(
                        (
                            "duration",
                            best_b["bucket"],
                            f"Most rendered Shorts ({best_b['clips_count']}) fall in the {best_b['bucket']} bucket. Sync YouTube stats after publishing to compare retention.",
                            best_b,
                        )
                    )

            if s["completed_clips"] > s["published_videos"]:
                pending = s["completed_clips"] - s["published_videos"]
                recs.append(
                    (
                        "publishing",
                        "backlog",
                        f"{pending} rendered Short(s) are not yet published. Review metadata and approve them in Publishing Center.",
                        {"completed_clips": s["completed_clips"], "published_videos": s["published_videos"]},
                    )
                )

        now = utc_now_iso()
        saved: list[dict[str, Any]] = []
        with self.db.connect() as conn:
            conn.execute("DELETE FROM optimization_recommendations;")
            for scope_type, scope_key, text, metrics in recs:
                metrics_json = json.dumps(metrics, ensure_ascii=False)
                cursor = conn.execute(
                    """
                    INSERT INTO optimization_recommendations (
                        scope_type, scope_key, recommendation_text, supporting_metrics_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (scope_type, scope_key, text, metrics_json, now),
                )
                saved.append(
                    {
                        "id": int(cursor.lastrowid),
                        "scope_type": scope_type,
                        "scope_key": scope_key,
                        "recommendation_text": text,
                        "supporting_metrics": metrics,
                        "created_at": now,
                    }
                )
        return saved
