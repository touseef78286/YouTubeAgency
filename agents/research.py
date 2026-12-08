"""Phase 7 Research Agent: permitted content discovery, allowlist management, and task promotion."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any, Callable
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

from agents.analyzer import NICHE_KEYWORDS
from engine.db import Database, utc_now_iso
from engine.media_input import inspect_video_ffprobe
from engine.task_queue import TaskQueue
from integrations.youtube import YouTubeClient

VALID_PROVIDERS = ("youtube_cc", "archive_org", "approved_creator")


class DiscoveryValidationError(ValueError):
    """Raised when discovery inputs or preconditions fail validation."""


class DiscoveryConflictError(RuntimeError):
    """Raised when a download conflicts with an active heavy processing job."""


class DiscoveryNotFoundError(LookupError):
    """Raised when a discovery result or approved creator is not found."""


def parse_iso8601_duration(iso_str: str | None) -> float:
    """Parse ISO-8601 duration strings like 'PT1M25S' into seconds."""
    if not iso_str or not isinstance(iso_str, str):
        return 0.0
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso_str.strip())
    if not m:
        return 0.0
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return float(hours * 3600 + minutes * 60 + seconds)


def _score_candidate(
    *,
    title: str,
    channel: str,
    duration_seconds: float,
    query: str,
    niche: str,
) -> float:
    text_tokens = set(re.findall(r"[a-z0-9]+", f"{title} {channel}".lower()))
    query_tokens = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 2}
    niche_tokens = set(NICHE_KEYWORDS.get(niche, ()))

    score = 40.0
    if query_tokens:
        overlap = len(text_tokens & query_tokens) / len(query_tokens)
        score += overlap * 35.0
    if niche_tokens:
        n_hits = len(text_tokens & niche_tokens)
        score += min(15.0, n_hits * 5.0)
    if 20.0 <= duration_seconds <= 900.0:
        score += 10.0
    elif duration_seconds > 0:
        score += 4.0
    return round(min(100.0, score), 2)


def _row_to_creator_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "platform": row["platform"],
        "channel_or_creator_name": row["channel_or_creator_name"],
        "channel_url_or_id": row["channel_url_or_id"],
        "permission_type": row["permission_type"],
        "permission_note": row["permission_note"],
        "active_flag": bool(row["active_flag"]),
        "created_at": row["created_at"],
    }


def _row_to_discovery_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "query": row["query"],
        "niche": row["niche"],
        "provider": row["provider"],
        "external_id": row["external_id"],
        "title": row["title"],
        "channel_name": row["channel_name"],
        "source_url": row["source_url"],
        "duration_seconds": row["duration_seconds"],
        "license_type": row["license_type"],
        "attribution_text": row["attribution_text"],
        "relevance_score": row["relevance_score"],
        "review_status": row["review_status"],
        "imported_task_id": row["imported_task_id"],
        "created_at": row["created_at"],
    }


class ResearchAgent:
    """Discovers explicitly licensed/permitted content and promotes candidates into tasks."""

    def __init__(
        self,
        *,
        db: Database,
        task_queue: TaskQueue,
        youtube_client: YouTubeClient,
        incoming_dir: Path,
        ffprobe_bin: str = "ffprobe",
        min_free_disk_gb: float = 5.0,
        job_lock: threading.Lock | None = None,
        archive_fetch_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        youtube_search_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        download_fn: Callable[[str, Path], Path] | None = None,
    ) -> None:
        self.db = db
        self.task_queue = task_queue
        self.youtube_client = youtube_client
        self.incoming_dir = Path(incoming_dir)
        self.ffprobe_bin = ffprobe_bin
        self.min_free_disk_gb = float(min_free_disk_gb)
        self._job_lock = job_lock if job_lock is not None else threading.Lock()
        self._archive_fetch_fn = archive_fetch_fn
        self._youtube_search_fn = youtube_search_fn
        self._download_fn = download_fn

    # --- Approved Creators Allowlist ---

    def list_creators(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM approved_creators ORDER BY id DESC;"
            ).fetchall()
        return [_row_to_creator_dict(r) for r in rows]

    def add_creator(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise DiscoveryValidationError("Request payload must be a JSON object.")
        platform = str(payload.get("platform") or "").strip()
        name = str(payload.get("channel_or_creator_name") or "").strip()
        url_or_id = str(payload.get("channel_url_or_id") or "").strip()
        perm_type = str(payload.get("permission_type") or "").strip()
        perm_note = str(payload.get("permission_note") or "").strip()

        if not platform or not name or not url_or_id or not perm_type or not perm_note:
            raise DiscoveryValidationError(
                "platform, channel_or_creator_name, channel_url_or_id, permission_type, and permission_note are all required."
            )

        now = utc_now_iso()
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO approved_creators (
                    platform, channel_or_creator_name, channel_url_or_id,
                    permission_type, permission_note, active_flag, created_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?);
                """,
                (platform[:60], name[:160], url_or_id[:500], perm_type[:80], perm_note[:1000], now),
            )
            row = conn.execute(
                "SELECT * FROM approved_creators WHERE id = ?;", (cursor.lastrowid,)
            ).fetchone()
        return _row_to_creator_dict(row)

    def delete_creator(self, creator_id: int) -> None:
        with self.db.connect() as conn:
            cursor = conn.execute(
                "DELETE FROM approved_creators WHERE id = ?;", (creator_id,)
            )
            if cursor.rowcount == 0:
                raise DiscoveryNotFoundError(f"Approved creator #{creator_id} was not found.")

    # --- Permitted Content Discovery ---

    def _search_youtube_cc(self, query: str, max_results: int) -> list[dict[str, Any]]:
        if self._youtube_search_fn is not None:
            return self._youtube_search_fn(query, max_results)

        creds = self.youtube_client._load_credentials()
        if creds is None:
            return []

        service = self.youtube_client._build_service(creds)
        search_resp = (
            service.search()
            .list(
                part="snippet",
                q=query,
                type="video",
                videoLicense="creativeCommon",
                maxResults=max_results,
            )
            .execute()
        )
        video_ids = [
            (item.get("id") or {}).get("videoId")
            for item in (search_resp.get("items") or [])
            if (item.get("id") or {}).get("videoId")
        ]
        if not video_ids:
            return []

        details_resp = (
            service.videos()
            .list(part="snippet,contentDetails,status", id=",".join(video_ids))
            .execute()
        )
        results: list[dict[str, Any]] = []
        for item in details_resp.get("items") or []:
            status = item.get("status") or {}
            if status.get("license") != "creativeCommon":
                continue
            vid = str(item.get("id") or "")
            snippet = item.get("snippet") or {}
            content = item.get("contentDetails") or {}
            title = str(snippet.get("title") or "Untitled")
            channel = str(snippet.get("channelTitle") or "Unknown Creator")
            url = f"https://www.youtube.com/watch?v={vid}"
            results.append(
                {
                    "provider": "youtube_cc",
                    "external_id": vid,
                    "title": title,
                    "channel_name": channel,
                    "source_url": url,
                    "duration_seconds": parse_iso8601_duration(content.get("duration")),
                    "license_type": "creativeCommon (CC-BY)",
                    "attribution_text": f"CC-BY: {title} by {channel} ({url})",
                    "raw": item,
                }
            )
        return results

    def _search_archive_org(self, query: str, max_results: int) -> list[dict[str, Any]]:
        if self._archive_fetch_fn is not None:
            return self._archive_fetch_fn(query, max_results)

        q_expr = f"({query}) AND mediatype:movies AND (licenseurl:*creativecommons* OR licenseurl:*publicdomain*)"
        url = (
            "https://archive.org/advancedsearch.php"
            f"?q={quote_plus(q_expr)}"
            "&fl[]=identifier&fl[]=title&fl[]=creator&fl[]=licenseurl&fl[]=runtime"
            f"&rows={int(max_results)}&page=1&output=json"
        )
        req = Request(url, headers={"User-Agent": "YouTubeAgency/0.7"})
        with urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        docs = (data.get("response") or {}).get("docs") or []
        results: list[dict[str, Any]] = []
        for doc in docs:
            ident = str(doc.get("identifier") or "").strip()
            if not ident:
                continue
            title = str(doc.get("title") or ident)
            creator = str(doc.get("creator") or "Internet Archive Contributor")
            lic = str(doc.get("licenseurl") or "Public Domain / Open License")
            item_url = f"https://archive.org/details/{ident}"
            results.append(
                {
                    "provider": "archive_org",
                    "external_id": ident,
                    "title": title,
                    "channel_name": creator,
                    "source_url": item_url,
                    "duration_seconds": 0.0,
                    "license_type": lic,
                    "attribution_text": f"Source: {title} by {creator} ({item_url}) | License: {lic}",
                    "raw": doc,
                }
            )
        return results

    def _search_approved_creators(self, query: str) -> list[dict[str, Any]]:
        tokens = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 2]
        creators = self.list_creators()
        results: list[dict[str, Any]] = []
        for c in creators:
            if not c["active_flag"]:
                continue
            hay = f"{c['channel_or_creator_name']} {c['permission_note']} {c['platform']}".lower()
            if tokens and not any(t in hay for t in tokens):
                continue
            results.append(
                {
                    "provider": "approved_creator",
                    "external_id": f"creator_{c['id']}",
                    "title": f"Approved Creator: {c['channel_or_creator_name']} ({c['platform']})",
                    "channel_name": c["channel_or_creator_name"],
                    "source_url": c["channel_url_or_id"],
                    "duration_seconds": 0.0,
                    "license_type": c["permission_type"],
                    "attribution_text": c["permission_note"],
                    "raw": c,
                }
            )
        return results

    def search_permitted_content(
        self,
        *,
        query: str,
        niche: str,
        max_results: int = 10,
        providers: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search permitted providers, deduplicate, score, and persist candidates."""
        cleaned_query = " ".join(str(query or "").split())
        if not cleaned_query:
            raise DiscoveryValidationError("query is required and must be non-empty.")
        if niche not in self.task_queue.allowed_niches:
            raise DiscoveryValidationError("Selected niche is not in configured allowed niches.")
        limit = max(1, min(25, int(max_results)))

        chosen_providers = providers or list(VALID_PROVIDERS)
        for p in chosen_providers:
            if p not in VALID_PROVIDERS:
                raise DiscoveryValidationError(f"Unsupported discovery provider '{p}'.")

        raw_candidates: list[dict[str, Any]] = []
        provider_notes: dict[str, str] = {}

        if "approved_creator" in chosen_providers:
            c_res = self._search_approved_creators(cleaned_query)
            raw_candidates.extend(c_res)
            provider_notes["approved_creator"] = f"{len(c_res)} match(es)"

        if "youtube_cc" in chosen_providers:
            try:
                yt_res = self._search_youtube_cc(cleaned_query, limit)
                raw_candidates.extend(yt_res)
                provider_notes["youtube_cc"] = (
                    f"{len(yt_res)} CC-BY result(s)"
                    if yt_res or self._youtube_search_fn is not None or self.youtube_client.has_token()
                    else "skipped (YouTube not connected)"
                )
            except Exception as exc:
                provider_notes["youtube_cc"] = f"error: {type(exc).__name__}"

        if "archive_org" in chosen_providers:
            try:
                ar_res = self._search_archive_org(cleaned_query, limit)
                raw_candidates.extend(ar_res)
                provider_notes["archive_org"] = f"{len(ar_res)} open-license result(s)"
            except Exception as exc:
                provider_notes["archive_org"] = f"error: {type(exc).__name__}"

        now = utc_now_iso()
        inserted_count = 0
        with self.db.connect() as conn:
            for item in raw_candidates:
                score = _score_candidate(
                    title=item["title"],
                    channel=item["channel_name"],
                    duration_seconds=float(item.get("duration_seconds") or 0.0),
                    query=cleaned_query,
                    niche=niche,
                )
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO discovery_results (
                        query, niche, provider, external_id, title, channel_name,
                        source_url, duration_seconds, license_type, attribution_text,
                        relevance_score, review_status, raw_summary_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'candidate', ?, ?);
                    """,
                    (
                        cleaned_query,
                        niche,
                        item["provider"],
                        item["external_id"],
                        item["title"][:240],
                        item["channel_name"][:160],
                        item["source_url"][:1000],
                        float(item.get("duration_seconds") or 0.0),
                        item["license_type"][:160],
                        item["attribution_text"][:1000],
                        score,
                        json.dumps(item.get("raw") or {}, ensure_ascii=False)[:4000],
                        now,
                    ),
                )
                if cursor.rowcount > 0:
                    inserted_count += 1

        results = self.list_results(review_status="candidate", limit=50)
        return {
            "inserted_count": inserted_count,
            "provider_notes": provider_notes,
            "results": results,
        }

    def list_results(
        self, *, review_status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if review_status and review_status != "all":
            if review_status not in ("candidate", "promoted", "dismissed"):
                raise DiscoveryValidationError(f"Invalid review_status '{review_status}'.")
            where = "WHERE review_status = ?"
            params.append(review_status)
        params.append(int(limit))
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM discovery_results {where} ORDER BY relevance_score DESC, id DESC LIMIT ?;",
                tuple(params),
            ).fetchall()
        return [_row_to_discovery_dict(r) for r in rows]

    def dismiss_result(self, discovery_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_results WHERE id = ?;", (discovery_id,)
            ).fetchone()
            if row is None:
                raise DiscoveryNotFoundError(f"Discovery result #{discovery_id} was not found.")
            conn.execute(
                "UPDATE discovery_results SET review_status = 'dismissed' WHERE id = ?;",
                (discovery_id,),
            )
            updated = conn.execute(
                "SELECT * FROM discovery_results WHERE id = ?;", (discovery_id,)
            ).fetchone()
        return _row_to_discovery_dict(updated)

    def _download_with_ytdlp(self, source_url: str, dest_dir: Path) -> Path:
        if self._download_fn is not None:
            return self._download_fn(source_url, dest_dir)

        dest_dir.mkdir(parents=True, exist_ok=True)
        out_tmpl = str(dest_dir / "disc_%(id)s.%(ext)s")
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "-f",
            "mp4/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best",
            "-o",
            out_tmpl,
            "--print",
            "after_move:filepath",
            source_url,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
            raise RuntimeError(f"yt-dlp download failed: {detail[0]}")
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if not lines or not Path(lines[-1]).is_file():
            raise RuntimeError("yt-dlp did not produce an output file.")
        return Path(lines[-1])

    def promote_discovery_to_task(
        self,
        discovery_id: int,
        *,
        requested_shorts: int = 3,
        download_now: bool = False,
    ) -> dict[str, Any]:
        """Promote a permitted discovery candidate into a Task + authorized SourceRecord."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_results WHERE id = ?;", (discovery_id,)
            ).fetchone()
        if row is None:
            raise DiscoveryNotFoundError(f"Discovery result #{discovery_id} was not found.")
        disc = _row_to_discovery_dict(row)
        if disc["review_status"] == "dismissed":
            raise DiscoveryValidationError("Cannot promote a dismissed discovery result.")

        source_type = "url"
        source_input = disc["source_url"]
        imported_path: str | None = None
        media_meta_json: str | None = None
        validation_status = "pending"
        verified_at: str | None = None

        if download_now:
            if not self._job_lock.acquire(blocking=False):
                raise DiscoveryConflictError(
                    "Another processing or download job is currently active."
                )
            try:
                self.incoming_dir.mkdir(parents=True, exist_ok=True)
                free_gb = shutil.disk_usage(self.incoming_dir).free / (1024 ** 3)
                if free_gb < self.min_free_disk_gb:
                    raise DiscoveryValidationError(
                        f"Insufficient free disk space ({free_gb:.2f} GB free; minimum {self.min_free_disk_gb:.2f} GB required)."
                    )
                downloaded = self._download_with_ytdlp(disc["source_url"], self.incoming_dir)
                meta = inspect_video_ffprobe(downloaded, ffprobe_bin=self.ffprobe_bin, timeout=20)
                source_type = "local_file"
                source_input = str(downloaded)
                imported_path = str(downloaded)
                media_meta_json = json.dumps(meta, ensure_ascii=False)
                validation_status = "valid"
                verified_at = utc_now_iso()
            finally:
                self._job_lock.release()

        task = self.task_queue.create_task(
            {
                "title": disc["title"][:120],
                "instruction": f"Create {requested_shorts} Shorts from permitted {disc['provider']} source: {disc['title']}",
                "source_type": source_type,
                "source_input": source_input,
                "niche": disc["niche"],
                "requested_shorts": requested_shorts,
            }
        )

        now = utc_now_iso()
        license_note = f"{disc['license_type']} | {disc['attribution_text']}"[:1000]
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO source_records (
                    task_id, source_type, source_value, authorization_status,
                    license_or_permission_note, media_metadata_json, imported_path,
                    validation_status, validation_error, verified_at, created_at, updated_at
                )
                VALUES (?, ?, ?, 'authorized', ?, ?, ?, ?, NULL, ?, ?, ?);
                """,
                (
                    task["id"],
                    source_type,
                    source_input,
                    license_note,
                    media_meta_json,
                    imported_path,
                    validation_status,
                    verified_at,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE discovery_results
                SET review_status = 'promoted', imported_task_id = ?
                WHERE id = ?;
                """,
                (task["id"], discovery_id),
            )
            updated_disc = conn.execute(
                "SELECT * FROM discovery_results WHERE id = ?;", (discovery_id,)
            ).fetchone()

        return {
            "discovery": _row_to_discovery_dict(updated_disc),
            "task": task,
        }
