"""Official YouTube Data API v3 OAuth 2.0 and upload integration."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

DEFAULT_YOUTUBE_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)

YOUTUBE_CATEGORY_IDS: dict[str, str] = {
    "Gaming": "20",
    "Science & Technology": "28",
    "Education": "27",
    "Entertainment": "24",
    "People & Blogs": "22",
    "Comedy": "23",
    "Howto & Style": "26",
    "News & Politics": "25",
}


class YouTubeError(RuntimeError):
    """Base error for YouTube integration."""


class YouTubeConfigError(YouTubeError):
    """Raised when OAuth client_secret.json is missing or invalid."""


class YouTubeAuthError(YouTubeError):
    """Raised when YouTube OAuth authentication is missing or expired."""


class YouTubeUploadError(YouTubeError):
    """Raised when a YouTube upload fails or returns an invalid API response."""


class YouTubeClient:
    """Manages local OAuth 2.0 credentials and resumable YouTube Shorts uploads."""

    def __init__(
        self,
        *,
        client_secret_path: Path | str,
        token_path: Path | str,
        scopes: tuple[str, ...] | list[str] = DEFAULT_YOUTUBE_SCOPES,
        service_factory: Callable[[Any], Any] | None = None,
        flow_factory: Callable[[Path, tuple[str, ...]], Any] | None = None,
    ) -> None:
        self.client_secret_path = Path(client_secret_path)
        self.token_path = Path(token_path)
        self.scopes = tuple(scopes)
        self._service_factory = service_factory
        self._flow_factory = flow_factory

    def has_client_secret(self) -> bool:
        return self.client_secret_path.is_file()

    def has_token(self) -> bool:
        return self.token_path.is_file()

    def _load_credentials(self) -> Any | None:
        if not self.token_path.is_file():
            return None

        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        creds = Credentials.from_authorized_user_file(str(self.token_path), list(self.scopes))
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(creds.to_json(), encoding="utf-8")
        return creds if creds and creds.valid else None

    def _build_service(self, creds: Any) -> Any:
        if self._service_factory is not None:
            return self._service_factory(creds)
        from googleapiclient.discovery import build

        return build("youtube", "v3", credentials=creds, cache_discovery=False)

    def get_status(self) -> dict[str, Any]:
        """Return safe YouTube connection status without exposing any tokens or secrets."""
        secret_present = self.has_client_secret()
        token_present = self.has_token()
        quota_note = (
            "YouTube Data API v3 default quota is 10,000 units/day; "
            "each videos.insert upload uses ~1,600 units."
        )

        if not token_present:
            return {
                "client_secret_present": secret_present,
                "connected": False,
                "channel_id": None,
                "channel_title": None,
                "error": None if secret_present else "Client secret file not found.",
                "quota_note": quota_note,
            }

        try:
            creds = self._load_credentials()
            if creds is None:
                return {
                    "client_secret_present": secret_present,
                    "connected": False,
                    "channel_id": None,
                    "channel_title": None,
                    "error": "Saved OAuth token is invalid or expired.",
                    "quota_note": quota_note,
                }
            service = self._build_service(creds)
            resp = service.channels().list(part="snippet", mine=True).execute()
            items = resp.get("items") or []
            if not items:
                return {
                    "client_secret_present": secret_present,
                    "connected": True,
                    "channel_id": None,
                    "channel_title": "Authenticated (no channel returned)",
                    "error": None,
                    "quota_note": quota_note,
                }
            ch = items[0]
            return {
                "client_secret_present": secret_present,
                "connected": True,
                "channel_id": ch.get("id"),
                "channel_title": (ch.get("snippet") or {}).get("title"),
                "error": None,
                "quota_note": quota_note,
            }
        except Exception as exc:
            return {
                "client_secret_present": secret_present,
                "connected": False,
                "channel_id": None,
                "channel_title": None,
                "error": f"YouTube connection check failed: {type(exc).__name__}",
                "quota_note": quota_note,
            }

    def connect(self) -> dict[str, Any]:
        """Run local desktop OAuth 2.0 browser flow and store token locally."""
        if not self.has_client_secret():
            raise YouTubeConfigError(
                f"Missing OAuth client secret file at {self.client_secret_path}. "
                "Download your Desktop App OAuth JSON from Google Cloud Console and save it there."
            )

        if self._flow_factory is not None:
            flow = self._flow_factory(self.client_secret_path, self.scopes)
        else:
            from google_auth_oauthlib.flow import InstalledAppFlow

            flow = InstalledAppFlow.from_client_secrets_file(
                str(self.client_secret_path), scopes=list(self.scopes)
            )

        creds = flow.run_local_server(port=0)
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")
        return self.get_status()

    def disconnect(self) -> dict[str, Any]:
        """Remove local OAuth token file cleanly."""
        if self.token_path.is_file():
            self.token_path.unlink()
        return self.get_status()

    def upload_video(
        self,
        *,
        video_path: Path,
        title: str,
        description: str,
        tags: list[str],
        category: str,
        privacy_status: str = "private",
        scheduled_publish_at: str | None = None,
    ) -> dict[str, str]:
        """Upload a video via resumable videos.insert and verify returned video ID."""
        if not video_path.is_file():
            raise YouTubeUploadError(f"Video file not found: {video_path}")

        creds = self._load_credentials()
        if creds is None:
            raise YouTubeAuthError(
                "YouTube account is not connected. Connect your channel in Publishing Center first."
            )

        from googleapiclient.http import MediaFileUpload

        category_id = YOUTUBE_CATEGORY_IDS.get(category, "22")
        status_body: dict[str, Any] = {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        }
        if scheduled_publish_at and privacy_status == "private":
            status_body["publishAt"] = scheduled_publish_at

        body = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "tags": [t for t in tags if t][:15],
                "categoryId": category_id,
            },
            "status": status_body,
        }

        service = self._build_service(creds)
        media = MediaFileUpload(str(video_path), chunksize=1024 * 1024, resumable=True)
        request = service.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
        )

        response = None
        while response is None:
            _, response = request.next_chunk()

        if not isinstance(response, dict) or not response.get("id"):
            raise YouTubeUploadError(
                "YouTube API did not return a valid video ID after upload."
            )

        video_id = str(response["id"])
        return {
            "youtube_video_id": video_id,
            "youtube_url": f"https://www.youtube.com/shorts/{video_id}",
        }
