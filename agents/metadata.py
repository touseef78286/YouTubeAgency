"""Phase 5 AI Content Intelligence agent: Ollama moment re-ranking and Shorts metadata."""

from __future__ import annotations

import json
import threading
from typing import Any

from engine.db import Database, utc_now_iso
from integrations.ai import OllamaClient, OllamaResponseError

ALLOWED_YOUTUBE_CATEGORIES = (
    "Gaming",
    "Science & Technology",
    "Education",
    "Entertainment",
    "People & Blogs",
    "Comedy",
    "Howto & Style",
    "News & Politics",
)

NICHE_DEFAULT_CATEGORY: dict[str, str] = {
    "Gaming highlights": "Gaming",
    "Streamer highlights": "Gaming",
    "Funny gaming moments": "Gaming",
    "Podcasts": "People & Blogs",
    "Interviews": "People & Blogs",
    "Educational content": "Education",
    "Entertainment": "Entertainment",
    "Commentary": "News & Politics",
    "Interesting discussions": "People & Blogs",
    "Technology content": "Science & Technology",
    "General informative clips": "Education",
}


class MetadataValidationError(ValueError):
    """Raised when metadata inputs or preconditions fail validation."""


class MetadataConflictError(RuntimeError):
    """Raised when another heavy processing or AI job is currently active."""


class MetadataNotFoundError(LookupError):
    """Raised when a requested clip or metadata record is not found."""


def _truncate_title(title: str, max_len: int = 100) -> str:
    cleaned = " ".join(title.strip().split())
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 1].rsplit(" ", 1)[0].strip()
    return cut if len(cut) >= 10 else cleaned[:max_len].strip()


def _normalize_hashtags(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return ["#Shorts"]
    seen: set[str] = set()
    tags: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        token = "".join(ch for ch in item.strip() if ch.isalnum() or ch in ("_", "#"))
        if not token:
            continue
        if not token.startswith("#"):
            token = f"#{token}"
        if len(token) < 2:
            continue
        key = token.lower()
        if key not in seen:
            seen.add(key)
            tags.append(token)
        if len(tags) >= 6:
            break
    if "#shorts" not in seen:
        if len(tags) >= 6:
            tags[-1] = "#Shorts"
        else:
            tags.append("#Shorts")
    return tags


def _normalize_keywords(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    kws: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.strip().split())
        if not cleaned or len(cleaned) > 50:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            kws.append(cleaned)
        if len(kws) >= 10:
            break
    return kws


def _normalize_category(raw: Any, niche: str) -> str:
    if isinstance(raw, str):
        candidate = " ".join(raw.strip().split())
        for cat in ALLOWED_YOUTUBE_CATEGORIES:
            if candidate.lower() == cat.lower():
                return cat
    return NICHE_DEFAULT_CATEGORY.get(niche, "Entertainment")


def _row_to_metadata_dict(row: Any) -> dict[str, Any]:
    try:
        hashtags = json.loads(row["hashtags_json"] or "[]")
    except json.JSONDecodeError:
        hashtags = []
    try:
        keywords = json.loads(row["keywords_json"] or "[]")
    except json.JSONDecodeError:
        keywords = []
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "exported_clip_id": row["exported_clip_id"],
        "candidate_moment_id": row["candidate_moment_id"],
        "title": row["title"],
        "description": row["description"],
        "hashtags": hashtags,
        "hashtags_json": row["hashtags_json"],
        "keywords": keywords,
        "keywords_json": row["keywords_json"],
        "suggested_category": row["suggested_category"],
        "pinned_comment": row["pinned_comment"],
        "model_used": row["model_used"],
        "owner_edited_flag": bool(row["owner_edited_flag"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ContentIntelligenceAgent:
    """Coordinates Ollama-backed moment re-ranking and grounded Shorts metadata generation."""

    def __init__(
        self,
        *,
        db: Database,
        ai_client: OllamaClient,
        job_lock: threading.Lock | None = None,
    ) -> None:
        self.db = db
        self.ai_client = ai_client
        self._job_lock = job_lock if job_lock is not None else threading.Lock()

    def rank_task_moments(
        self,
        *,
        task: dict[str, Any],
        analysis: dict[str, Any] | None,
        moments: list[dict[str, Any]],
        apply_selection: bool = True,
    ) -> list[dict[str, Any]]:
        """Evaluate Phase 3 candidate moments via local Ollama without inventing timestamps."""
        if analysis is None or analysis["status"] != "completed":
            raise MetadataValidationError(
                "Task must have a completed Phase 3 analysis before AI ranking."
            )
        if not moments:
            raise MetadataValidationError("No candidate moments exist for this task.")

        if not self._job_lock.acquire(blocking=False):
            raise MetadataConflictError(
                "Another processing or AI job is currently running. Wait for it to finish."
            )

        try:
            moment_map = {int(m["id"]): m for m in moments}
            compact_moments = [
                {
                    "moment_id": int(m["id"]),
                    "duration_seconds": m["duration_seconds"],
                    "heuristic_score": m["score"],
                    "excerpt": " ".join(str(m["excerpt"]).split())[:420],
                }
                for m in moments
            ]

            system_prompt = (
                "You are a YouTube Shorts editorial assistant. "
                "Evaluate candidate video moments strictly based on their actual transcript excerpts, "
                "the target niche, and the owner's instruction. "
                "Do NOT invent timestamps or claims not supported by the excerpt. "
                "Return ONLY valid JSON."
            )
            user_prompt = (
                f"Target niche: {task['niche']}\n"
                f"Owner instruction: {task['instruction']}\n"
                f"Candidate moments:\n{json.dumps(compact_moments, ensure_ascii=False)}\n\n"
                "Return JSON with exactly this shape:\n"
                '{"rankings": [{"moment_id": <int>, "ai_score": <number 0-100>, "rationale": "<concise 1-sentence reason>"}]}'
            )

            def _validate_rankings(obj: dict[str, Any]) -> dict[str, Any]:
                raw_list = obj.get("rankings")
                if not isinstance(raw_list, list) or not raw_list:
                    raise OllamaResponseError("Ollama response missing non-empty 'rankings' list.")
                cleaned: list[dict[str, Any]] = []
                seen_ids: set[int] = set()
                for entry in raw_list:
                    if not isinstance(entry, dict):
                        continue
                    try:
                        mid = int(entry.get("moment_id"))
                        score = float(entry.get("ai_score"))
                    except (TypeError, ValueError):
                        continue
                    if mid not in moment_map or mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                    clamped = round(max(0.0, min(100.0, score)), 2)
                    rationale = " ".join(str(entry.get("rationale") or "").split())[:300]
                    if not rationale:
                        rationale = "Evaluated by local AI against niche and instruction."
                    cleaned.append(
                        {"moment_id": mid, "ai_score": clamped, "rationale": rationale}
                    )
                if not cleaned:
                    raise OllamaResponseError(
                        "Ollama rankings contained no valid candidate moment IDs."
                    )
                return {"rankings": cleaned}

            validated = self.ai_client.generate_json(
                prompt=user_prompt,
                system=system_prompt,
                schema_validator=_validate_rankings,
            )

            ranked_by_id = {r["moment_id"]: r for r in validated["rankings"]}
            now = utc_now_iso()

            with self.db.connect() as conn:
                for m in moments:
                    mid = int(m["id"])
                    if mid in ranked_by_id:
                        r = ranked_by_id[mid]
                        conn.execute(
                            """
                            UPDATE candidate_moments
                            SET ai_score = ?, ai_rationale = ?, ai_model = ?, ai_ranked_at = ?
                            WHERE id = ?;
                            """,
                            (r["ai_score"], r["rationale"], self.ai_client.model, now, mid),
                        )

                if apply_selection:
                    req_count = max(1, int(task.get("requested_shorts", 1)))
                    ordered_rows = conn.execute(
                        """
                        SELECT id FROM candidate_moments
                        WHERE analysis_id = ?
                        ORDER BY COALESCE(ai_score, score) DESC, start_seconds ASC;
                        """,
                        (analysis["id"],),
                    ).fetchall()
                    top_ids = {int(r["id"]) for r in ordered_rows[:req_count]}
                    for r in ordered_rows:
                        rid = int(r["id"])
                        conn.execute(
                            "UPDATE candidate_moments SET selected_flag = ? WHERE id = ?;",
                            (1 if rid in top_ids else 0, rid),
                        )

                updated_rows = conn.execute(
                    """
                    SELECT * FROM candidate_moments
                    WHERE analysis_id = ?
                    ORDER BY COALESCE(ai_score, score) DESC, start_seconds ASC;
                    """,
                    (analysis["id"],),
                ).fetchall()

            return [
                {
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
                    "ai_score": row["ai_score"],
                    "ai_rationale": row["ai_rationale"],
                    "ai_model": row["ai_model"],
                    "ai_ranked_at": row["ai_ranked_at"],
                    "created_at": row["created_at"],
                }
                for row in updated_rows
            ]
        finally:
            self._job_lock.release()

    def _get_clip_and_context(self, clip_id: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        with self.db.connect() as conn:
            clip_row = conn.execute(
                "SELECT * FROM exported_clips WHERE id = ?;", (clip_id,)
            ).fetchone()
            if clip_row is None:
                raise MetadataNotFoundError(f"Exported clip #{clip_id} was not found.")
            task_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?;", (clip_row["task_id"],)
            ).fetchone()
            moment_row = conn.execute(
                "SELECT * FROM candidate_moments WHERE id = ?;",
                (clip_row["candidate_moment_id"],),
            ).fetchone()
            if task_row is None or moment_row is None:
                raise MetadataNotFoundError(f"Linked task or moment for clip #{clip_id} was not found.")
        return dict(clip_row), dict(task_row), dict(moment_row)

    def get_clip_metadata(self, clip_id: int) -> dict[str, Any]:
        """Return an exported clip and its generated/edited metadata if present."""
        clip_row, _, moment_row = self._get_clip_and_context(clip_id)
        with self.db.connect() as conn:
            meta_row = conn.execute(
                "SELECT * FROM clip_metadata WHERE exported_clip_id = ?;", (clip_id,)
            ).fetchone()
        return {
            "clip": clip_row,
            "moment": moment_row,
            "metadata": _row_to_metadata_dict(meta_row) if meta_row else None,
        }

    def generate_clip_metadata(self, clip_id: int) -> dict[str, Any]:
        """Generate grounded YouTube Shorts metadata for an exported clip using local Ollama."""
        clip_row, task_row, moment_row = self._get_clip_and_context(clip_id)

        if not self._job_lock.acquire(blocking=False):
            raise MetadataConflictError(
                "Another processing or AI job is currently running. Wait for it to finish."
            )

        try:
            excerpt = " ".join(str(moment_row["excerpt"]).split())[:1200]
            niche = str(task_row["niche"])
            system_prompt = (
                "You are a careful YouTube Shorts metadata writer. "
                "Write accurate, truthful metadata strictly grounded in the clip's transcript excerpt. "
                "Never make fake claims, misleading clickbait, or unrelated keyword stuffing. "
                "Return ONLY valid JSON."
            )
            user_prompt = (
                f"Niche: {niche}\n"
                f"Clip duration: {moment_row['duration_seconds']} seconds\n"
                f"Task instruction: {task_row['instruction']}\n"
                f"Actual clip transcript excerpt:\n\"{excerpt}\"\n\n"
                f"Allowed suggested_category values: {', '.join(ALLOWED_YOUTUBE_CATEGORIES)}\n\n"
                "Return JSON with exactly these fields:\n"
                "{\n"
                '  "title": "<punchy curiosity-driven YouTube Shorts title under 70 chars>",\n'
                '  "description": "<2-3 sentence high-retention summary grounded in the clip>",\n'
                '  "hashtags": ["#Shorts", "#Tag2", "#Tag3"],\n'
                '  "keywords": ["keyword 1", "keyword 2", "keyword 3"],\n'
                '  "suggested_category": "<one allowed category>",\n'
                '  "pinned_comment": "<engaging viewer question grounded in the clip>"\n'
                "}"
            )

            def _validate_meta(obj: dict[str, Any]) -> dict[str, Any]:
                raw_title = obj.get("title")
                raw_desc = obj.get("description")
                if not isinstance(raw_title, str) or not raw_title.strip():
                    raise OllamaResponseError("Ollama metadata output missing non-empty 'title'.")
                if not isinstance(raw_desc, str) or not raw_desc.strip():
                    raise OllamaResponseError("Ollama metadata output missing non-empty 'description'.")
                title = _truncate_title(raw_title, 70)
                description = " ".join(raw_desc.strip().split())[:2000]
                hashtags = _normalize_hashtags(obj.get("hashtags"))
                keywords = _normalize_keywords(obj.get("keywords"))
                category = _normalize_category(obj.get("suggested_category"), niche)
                pinned = " ".join(str(obj.get("pinned_comment") or "").split())[:500]
                return {
                    "title": title,
                    "description": description,
                    "hashtags": hashtags,
                    "keywords": keywords,
                    "suggested_category": category,
                    "pinned_comment": pinned,
                }

            cleaned = self.ai_client.generate_json(
                prompt=user_prompt,
                system=system_prompt,
                schema_validator=_validate_meta,
            )

            now = utc_now_iso()
            hashtags_json = json.dumps(cleaned["hashtags"], ensure_ascii=False)
            keywords_json = json.dumps(cleaned["keywords"], ensure_ascii=False)

            with self.db.connect() as conn:
                existing = conn.execute(
                    "SELECT id FROM clip_metadata WHERE exported_clip_id = ?;", (clip_id,)
                ).fetchone()
                if existing is not None:
                    conn.execute(
                        """
                        UPDATE clip_metadata
                        SET title = ?, description = ?, hashtags_json = ?, keywords_json = ?,
                            suggested_category = ?, pinned_comment = ?, model_used = ?,
                            owner_edited_flag = 0, updated_at = ?
                        WHERE id = ?;
                        """,
                        (
                            cleaned["title"],
                            cleaned["description"],
                            hashtags_json,
                            keywords_json,
                            cleaned["suggested_category"],
                            cleaned["pinned_comment"],
                            self.ai_client.model,
                            now,
                            existing["id"],
                        ),
                    )
                    meta_id = int(existing["id"])
                else:
                    cursor = conn.execute(
                        """
                        INSERT INTO clip_metadata (
                            task_id, exported_clip_id, candidate_moment_id,
                            title, description, hashtags_json, keywords_json,
                            suggested_category, pinned_comment, model_used,
                            owner_edited_flag, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
                        """,
                        (
                            task_row["id"],
                            clip_id,
                            moment_row["id"],
                            cleaned["title"],
                            cleaned["description"],
                            hashtags_json,
                            keywords_json,
                            cleaned["suggested_category"],
                            cleaned["pinned_comment"],
                            self.ai_client.model,
                            now,
                            now,
                        ),
                    )
                    meta_id = int(cursor.lastrowid)
                row = conn.execute(
                    "SELECT * FROM clip_metadata WHERE id = ?;", (meta_id,)
                ).fetchone()
            return _row_to_metadata_dict(row)
        finally:
            self._job_lock.release()

    def update_clip_metadata(self, clip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and save manual owner edits to clip metadata (sets owner_edited_flag=1)."""
        if not isinstance(payload, dict):
            raise MetadataValidationError("Request payload must be a JSON object.")

        clip_row, task_row, moment_row = self._get_clip_and_context(clip_id)

        raw_title = payload.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise MetadataValidationError("title is required and must be a non-empty string.")
        title = " ".join(raw_title.strip().split())
        if len(title) > 100:
            raise MetadataValidationError("title must not exceed 100 characters.")

        raw_desc = payload.get("description")
        if not isinstance(raw_desc, str) or not raw_desc.strip():
            raise MetadataValidationError("description is required and must be a non-empty string.")
        description = raw_desc.strip()
        if len(description) > 5000:
            raise MetadataValidationError("description must not exceed 5000 characters.")

        raw_hashtags = payload.get("hashtags", [])
        if isinstance(raw_hashtags, str):
            raw_hashtags = [h.strip() for h in raw_hashtags.replace(",", " ").split() if h.strip()]
        if not isinstance(raw_hashtags, list):
            raise MetadataValidationError("hashtags must be a list of strings.")
        hashtags = _normalize_hashtags(raw_hashtags)

        raw_keywords = payload.get("keywords", [])
        if isinstance(raw_keywords, str):
            raw_keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]
        if not isinstance(raw_keywords, list):
            raise MetadataValidationError("keywords must be a list of strings.")
        keywords = _normalize_keywords(raw_keywords)

        raw_cat = payload.get("suggested_category")
        if not isinstance(raw_cat, str) or not raw_cat.strip():
            raise MetadataValidationError("suggested_category is required.")
        suggested_category = _normalize_category(raw_cat, str(task_row["niche"]))

        raw_pinned = payload.get("pinned_comment", "")
        if not isinstance(raw_pinned, str):
            raise MetadataValidationError("pinned_comment must be a string.")
        pinned_comment = raw_pinned.strip()
        if len(pinned_comment) > 500:
            raise MetadataValidationError("pinned_comment must not exceed 500 characters.")

        now = utc_now_iso()
        hashtags_json = json.dumps(hashtags, ensure_ascii=False)
        keywords_json = json.dumps(keywords, ensure_ascii=False)

        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT id, model_used FROM clip_metadata WHERE exported_clip_id = ?;",
                (clip_id,),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE clip_metadata
                    SET title = ?, description = ?, hashtags_json = ?, keywords_json = ?,
                        suggested_category = ?, pinned_comment = ?,
                        owner_edited_flag = 1, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        title,
                        description,
                        hashtags_json,
                        keywords_json,
                        suggested_category,
                        pinned_comment,
                        now,
                        existing["id"],
                    ),
                )
                meta_id = int(existing["id"])
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO clip_metadata (
                        task_id, exported_clip_id, candidate_moment_id,
                        title, description, hashtags_json, keywords_json,
                        suggested_category, pinned_comment, model_used,
                        owner_edited_flag, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', 1, ?, ?);
                    """,
                    (
                        task_row["id"],
                        clip_id,
                        moment_row["id"],
                        title,
                        description,
                        hashtags_json,
                        keywords_json,
                        suggested_category,
                        pinned_comment,
                        now,
                        now,
                    ),
                )
                meta_id = int(cursor.lastrowid)
            row = conn.execute(
                "SELECT * FROM clip_metadata WHERE id = ?;", (meta_id,)
            ).fetchone()

        return _row_to_metadata_dict(row)
