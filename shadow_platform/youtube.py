"""First-party YouTube Data API integration.

Credentials are never stored in the repository or in code. Each channel
owns a JSON credential file at
``<credentials_root>/<channel_slug>/youtube.json`` containing the OAuth
client id/secret and refresh token created by the channel owner in
Google Cloud Console.

When a channel has no credential file, publishing is simply unavailable
for that channel; Shadow Files will not attempt an upload.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from shadow_platform.config import PlatformConfig
from shadow_platform.errors import PublicationError

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
ANALYTICS_URL = "https://youtubeanalytics.googleapis.com/v2/reports"


@dataclass(frozen=True)
class YouTubeCredentials:
    client_id: str
    client_secret: str
    refresh_token: str
    channel_title: str = ""

    def as_dict(self) -> dict[str, Any]:
        # never log or serialise the secrets outside the credential file
        return {"channel_title": self.channel_title or "(authorised)"}


@dataclass(frozen=True)
class UploadRequest:
    video_path: str
    title: str
    description: str
    tags: tuple[str, ...] = ()
    category_id: str = "22"
    privacy_status: str = "private"
    thumbnail_path: str | None = None
    publish_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.privacy_status not in {"private", "unlisted", "public"}:
            raise ValueError("privacy_status must be private, unlisted or public")
        if not Path(self.video_path).is_file():
            raise PublicationError(f"Video file does not exist: {self.video_path}")
        if not self.title.strip():
            raise PublicationError("A YouTube upload requires a title.")


@dataclass(frozen=True)
class UploadResult:
    success: bool
    video_id: str | None = None
    video_url: str | None = None
    error: str | None = None
    thumbnail_uploaded: bool = False
    uploaded_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["uploaded_at"] = self.uploaded_at.isoformat() if self.uploaded_at else None
        return data


class YouTubeClient:
    """Minimal official-API client (stdlib HTTP, no vendor SDK)."""

    def __init__(self, config: PlatformConfig, credentials: YouTubeCredentials) -> None:
        self._config = config
        self._credentials = credentials
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    # -- credentials --------------------------------------------------

    @staticmethod
    def credential_path(config: PlatformConfig, channel_slug: str) -> Path:
        return Path(config.credentials_root) / channel_slug / "youtube.json"

    @classmethod
    def load_credentials(
        cls, config: PlatformConfig, channel_slug: str
    ) -> YouTubeCredentials | None:
        path = cls.credential_path(config, channel_slug)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        required = {"client_id", "client_secret", "refresh_token"}
        if not required.issubset(data):
            return None
        return YouTubeCredentials(
            client_id=data["client_id"],
            client_secret=data["client_secret"],
            refresh_token=data["refresh_token"],
            channel_title=data.get("channel_title", ""),
        )

    @classmethod
    def save_credentials(
        cls, config: PlatformConfig, channel_slug: str, credentials: YouTubeCredentials
    ) -> Path:
        path = cls.credential_path(config, channel_slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "client_id": credentials.client_id,
                    "client_secret": credentials.client_secret,
                    "refresh_token": credentials.refresh_token,
                    "channel_title": credentials.channel_title,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        path.chmod(0o600)
        return path

    # -- auth ---------------------------------------------------------

    def _authorise(self) -> str:
        import time

        if self._access_token and time.time() < self._expires_at - 60:
            return self._access_token

        payload = urllib.parse.urlencode(
            {
                "client_id": self._credentials.client_id,
                "client_secret": self._credentials.client_secret,
                "refresh_token": self._credentials.refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")

        request = urllib.request.Request(
            TOKEN_URL,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise PublicationError(
                f"YouTube authorisation failed with HTTP {exc.code}. "
                "Check the channel's OAuth refresh token."
            ) from exc
        except urllib.error.URLError as exc:
            raise PublicationError(
                f"YouTube is unreachable: {exc.reason}"
            ) from exc

        token = data.get("access_token")
        if not token:
            raise PublicationError("YouTube did not return an access token.")
        self._access_token = token
        self._expires_at = time.time() + float(data.get("expires_in", 3600))
        return token

    # -- upload -------------------------------------------------------

    def upload(self, request: UploadRequest) -> UploadResult:
        token = self._authorise()
        body = {
            "snippet": {
                "title": request.title,
                "description": request.description,
                "tags": list(request.tags),
                "categoryId": request.category_id,
            },
            "status": {
                "privacyStatus": request.privacy_status,
                "selfDeclaredMadeForKids": False,
            },
        }
        if request.publish_at is not None:
            if request.publish_at.tzinfo is None:
                raise PublicationError("publish_at must be timezone-aware")
            body["status"]["publishAt"] = request.publish_at.isoformat()
            body["status"]["privacyStatus"] = "private"

        boundary = "----shadow-files-upload"
        video_bytes = Path(request.video_path).read_bytes()
        metadata = json.dumps(body).encode("utf-8")

        payload = b"".join(
            [
                f"--{boundary}\r\n".encode(),
                b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
                metadata,
                b"\r\n",
                f"--{boundary}\r\n".encode(),
                b"Content-Type: video/mp4\r\n\r\n",
                video_bytes,
                b"\r\n",
                f"--{boundary}--\r\n".encode(),
            ]
        )

        url = (
            f"{UPLOAD_URL}?uploadType=multipart&part=snippet,status"
        )
        http_request = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            method="POST",
        )

        uploaded_at = None
        try:
            with urllib.request.urlopen(http_request, timeout=600) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:600]
            return UploadResult(
                success=False, error=f"YouTube HTTP {exc.code}: {detail}"
            )
        except urllib.error.URLError as exc:
            return UploadResult(success=False, error=f"YouTube unreachable: {exc.reason}")

        video_id = data.get("id")
        if not video_id:
            return UploadResult(success=False, error="YouTube returned no video id")

        thumbnail_uploaded = False
        if request.thumbnail_path:
            thumbnail_uploaded = self.set_thumbnail(video_id, request.thumbnail_path)

        from datetime import timezone

        uploaded_at = datetime.now(timezone.utc)
        return UploadResult(
            success=True,
            video_id=video_id,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            thumbnail_uploaded=thumbnail_uploaded,
            uploaded_at=uploaded_at,
        )

    def set_thumbnail(self, video_id: str, thumbnail_path: str) -> bool:
        token = self._authorise()
        data = Path(thumbnail_path).read_bytes()
        url = f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}"
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "image/png",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                response.read()
            return True
        except (urllib.error.HTTPError, urllib.error.URLError):
            return False

    # -- analytics ----------------------------------------------------

    def analytics(
        self,
        *,
        start_date: str,
        end_date: str,
        metrics: str = "views,estimatedMinutesWatched,averageViewDuration",
        dimensions: str = "video",
    ) -> list[dict[str, Any]]:
        """Fetch real channel analytics for the authorised account."""

        token = self._authorise()
        query = urllib.parse.urlencode(
            {
                "ids": "channel==MINE",
                "startDate": start_date,
                "endDate": end_date,
                "metrics": metrics,
                "dimensions": dimensions,
                "sort": "-views",
                "maxResults": 50,
            }
        )
        request = urllib.request.Request(
            f"{ANALYTICS_URL}?{query}",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise PublicationError(
                f"YouTube Analytics request failed with HTTP {exc.code}"
            ) from exc

        headers = [column["name"] for column in data.get("columnHeaders", [])]
        return [dict(zip(headers, row)) for row in data.get("rows", [])]
