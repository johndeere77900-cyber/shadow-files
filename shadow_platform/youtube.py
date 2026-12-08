"""First-party YouTube Data API integration.

Credentials are never stored in the repository or in code. Each channel
owns a JSON credential file at
``<credentials_root>/<channel_slug>/youtube.json`` containing the OAuth
client id/secret and refresh token created through the local OAuth flow in
``shadow_platform.oauth``.

When a channel has no credential file, publishing is simply unavailable
for that channel; Shadow Files will not attempt an upload.

Uploads use YouTube's resumable protocol: the file is streamed in chunks
instead of being read into memory, an interrupted transfer resumes from
the offset YouTube reports, and transient server errors are retried.
"""

from __future__ import annotations

import http.client
import json
import os
import time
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

SCOPE_YOUTUBE_UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
SCOPE_YOUTUBE_ANALYTICS = "https://www.googleapis.com/auth/yt-analytics.readonly"
SCOPE_YOUTUBE_MONETARY = (
    "https://www.googleapis.com/auth/yt-analytics-monetary.readonly"
)
SCOPE_YOUTUBE_READONLY = "https://www.googleapis.com/auth/youtube.readonly"

# Chunk boundaries must be a multiple of 256 KiB for the resumable protocol.
MIN_CHUNK_SIZE = 256 * 1024
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024
MAX_UPLOAD_ATTEMPTS = 4
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# Metrics that YouTube only releases with the monetary analytics scope.
MONETARY_METRICS = {
    "adImpressions",
    "cpm",
    "estimatedAdRevenue",
    "estimatedRedPartnerRevenue",
    "estimatedRevenue",
    "grossRevenue",
    "monetizedPlaybacks",
    "playbackBasedCpm",
}


@dataclass(frozen=True)
class YouTubeCredentials:
    client_id: str
    client_secret: str
    refresh_token: str
    channel_title: str = ""
    scopes: tuple[str, ...] = ()
    channel_id: str = ""
    token_uri: str = ""

    def as_dict(self) -> dict[str, Any]:
        # never log or serialise the secrets outside the credential file
        return {
            "channel_title": self.channel_title or "(authorised)",
            "channel_id": self.channel_id,
            "scopes": list(self.scopes),
        }

    def has_scope(self, scope: str) -> bool | None:
        """True/False when the granted scopes are known, None when unknown."""

        if not self.scopes:
            return None
        return scope in self.scopes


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
    bytes_sent: int = 0
    attempts: int = 0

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
        raw_scopes = data.get("scopes") or ()
        if isinstance(raw_scopes, str):
            raw_scopes = [scope for scope in raw_scopes.split(" ") if scope]
        return YouTubeCredentials(
            client_id=data["client_id"],
            client_secret=data["client_secret"],
            refresh_token=data["refresh_token"],
            channel_title=data.get("channel_title", ""),
            scopes=tuple(str(scope) for scope in raw_scopes),
            channel_id=data.get("channel_id", ""),
            token_uri=data.get("token_uri", ""),
        )

    @classmethod
    def save_credentials(
        cls, config: PlatformConfig, channel_slug: str, credentials: YouTubeCredentials
    ) -> Path:
        path = cls.credential_path(config, channel_slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "client_id": credentials.client_id,
                "client_secret": credentials.client_secret,
                "refresh_token": credentials.refresh_token,
                "channel_title": credentials.channel_title,
                "channel_id": credentials.channel_id,
                "scopes": list(credentials.scopes),
                "token_uri": credentials.token_uri,
                "connected_at": datetime.now().astimezone().isoformat(
                    timespec="seconds"
                ),
            },
            indent=2,
        )
        # Create with restrictive permissions before any secret is written so
        # the file is never briefly world-readable.
        descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
        finally:
            os.chmod(path, 0o600)
        return path

    # -- auth ---------------------------------------------------------

    def access_token(self, *, force: bool = False) -> str:
        """Return a usable access token, refreshing it when necessary."""

        return self._authorise(force=force)

    def _authorise(self, *, force: bool = False) -> str:
        if not force and self._access_token and time.time() < self._expires_at - 60:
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
            self._credentials.token_uri or TOKEN_URL,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise PublicationError(self._auth_error(exc)) from exc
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

    @staticmethod
    def _auth_error(exc: urllib.error.HTTPError) -> str:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            detail = str(payload.get("error", ""))
        except Exception:  # noqa: BLE001 - diagnostic only
            detail = ""
        if detail == "invalid_grant" or exc.code == 400:
            return (
                "YouTube authorisation failed (invalid_grant): the refresh token is "
                "revoked, expired or was not issued for this client. Reconnect with "
                "`python -m shadow_platform connect youtube --channel <slug>`."
            )
        if exc.code in {401, 403}:
            return (
                f"YouTube authorisation failed with HTTP {exc.code}; the OAuth "
                "client or its granted scopes are no longer valid. Reconnect the "
                "channel."
            )
        return (
            f"YouTube authorisation failed with HTTP {exc.code}. Check the "
            "channel's OAuth refresh token."
        )

    # -- upload -------------------------------------------------------

    def _metadata(self, request: UploadRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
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
        return body

    def upload(
        self,
        request: UploadRequest,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_attempts: int = MAX_UPLOAD_ATTEMPTS,
        timeout: float = 300.0,
    ) -> UploadResult:
        """Upload through the resumable protocol; never buffers the whole file."""

        if chunk_size < MIN_CHUNK_SIZE or chunk_size % MIN_CHUNK_SIZE != 0:
            raise ValueError(
                "chunk_size must be a whole multiple of 256 KiB for resumable uploads"
            )
        path = Path(request.video_path)
        total = path.stat().st_size
        if total <= 0:
            return UploadResult(success=False, error="Video file is empty")

        try:
            session_url = self._start_session(request, total, timeout=timeout)
        except PublicationError as exc:
            return UploadResult(success=False, error=str(exc))

        try:
            video, bytes_sent, attempts = self._send_chunks(
                session_url,
                path,
                total,
                chunk_size=chunk_size,
                max_attempts=max_attempts,
                timeout=timeout,
            )
        except PublicationError as exc:
            return UploadResult(
                success=False,
                error=f"{exc} (resume with: {session_url})",
            )

        video_id = video.get("id")
        if not video_id:
            return UploadResult(success=False, error="YouTube returned no video id")

        thumbnail_uploaded = False
        if request.thumbnail_path:
            thumbnail_uploaded = self.set_thumbnail(video_id, request.thumbnail_path)

        from datetime import timezone

        return UploadResult(
            success=True,
            video_id=video_id,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            thumbnail_uploaded=thumbnail_uploaded,
            uploaded_at=datetime.now(timezone.utc),
            bytes_sent=bytes_sent,
            attempts=attempts,
        )

    def _start_session(
        self, request: UploadRequest, total: int, *, timeout: float
    ) -> str:
        token = self._authorise()
        payload = json.dumps(self._metadata(request)).encode("utf-8")
        query = urllib.parse.urlencode(
            {"uploadType": "resumable", "part": "snippet,status"}
        )
        http_request = urllib.request.Request(
            f"{UPLOAD_URL}?{query}",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(total),
                "X-Upload-Content-Type": "video/mp4",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_request, timeout=timeout) as response:
                session = response.headers.get("Location")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise PublicationError(
                f"YouTube upload session failed with HTTP {exc.code}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise PublicationError(f"YouTube unreachable: {exc.reason}") from exc
        if not session:
            raise PublicationError(
                "YouTube did not return a resumable upload session URL."
            )
        return session

    @staticmethod
    def _connection(session_url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
        parsed = urllib.parse.urlsplit(session_url)
        if not parsed.hostname:
            raise PublicationError("Upload session URL is invalid.")
        if parsed.scheme == "https":
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                parsed.hostname, parsed.port or 443, timeout=timeout
            )
        else:
            connection = http.client.HTTPConnection(
                parsed.hostname, parsed.port or 80, timeout=timeout
            )
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        return connection, path

    def _put(
        self,
        session_url: str,
        body: bytes,
        headers: dict[str, str],
        *,
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        connection, path = self._connection(session_url, timeout)
        try:
            connection.request("PUT", path, body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            return response.status, dict(response.getheaders()), payload
        except (OSError, http.client.HTTPException) as exc:
            raise PublicationError(f"Upload transfer interrupted: {exc}") from exc
        finally:
            connection.close()

    @staticmethod
    def _received_offset(headers: dict[str, str], fallback: int) -> int:
        raw = headers.get("Range") or headers.get("range") or ""
        if not raw.startswith("bytes="):
            return fallback
        try:
            return int(raw.split("-")[-1]) + 1
        except ValueError:
            return fallback

    def upload_status(
        self, session_url: str, total_bytes: int, *, timeout: float = 60.0
    ) -> dict[str, Any]:
        """Ask YouTube how much of a resumable upload has been received."""

        status, headers, payload = self._put(
            session_url,
            b"",
            {"Content-Range": f"bytes */{total_bytes}", "Content-Length": "0"},
            timeout=timeout,
        )
        if status in {200, 201}:
            try:
                video = json.loads(payload.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                video = {}
            return {"status": "complete", "video_id": video.get("id")}
        if status == 308:
            return {"status": "incomplete", "offset": self._received_offset(headers, 0)}
        return {"status": f"HTTP {status}"}

    def _send_chunks(
        self,
        session_url: str,
        path: Path,
        total: int,
        *,
        chunk_size: int,
        max_attempts: int,
        timeout: float,
    ) -> tuple[dict[str, Any], int, int]:
        offset = 0
        attempts = 0
        sent = 0

        with path.open("rb") as handle:
            while offset < total:
                handle.seek(offset)
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                headers = {
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{total}",
                    "Content-Type": "video/mp4",
                }
                attempts += 1
                try:
                    status, response_headers, payload = self._put(
                        session_url, chunk, headers, timeout=timeout
                    )
                except PublicationError:
                    if attempts >= max_attempts:
                        raise
                    time.sleep(min(2 ** attempts, 10))
                    offset = self._query_offset(session_url, total, offset)
                    continue

                if status in {200, 201}:
                    sent += len(chunk)
                    try:
                        return json.loads(payload.decode("utf-8") or "{}"), sent, attempts
                    except json.JSONDecodeError as exc:
                        raise PublicationError(
                            "YouTube returned an unreadable upload response."
                        ) from exc
                if status == 308:
                    sent += len(chunk)
                    offset = self._received_offset(response_headers, offset + len(chunk))
                    continue
                if status in RETRYABLE_STATUS and attempts < max_attempts:
                    time.sleep(min(2 ** attempts, 10))
                    offset = self._query_offset(session_url, total, offset)
                    continue
                detail = payload.decode("utf-8", errors="replace")[:400]
                raise PublicationError(
                    f"YouTube upload failed with HTTP {status}: {detail}"
                )

        raise PublicationError(
            "Upload finished sending all chunks but YouTube never confirmed the video."
        )

    def _query_offset(self, session_url: str, total: int, fallback: int) -> int:
        try:
            status = self.upload_status(session_url, total)
        except PublicationError:
            return fallback
        if status.get("status") == "incomplete":
            return int(status.get("offset") or 0)
        return fallback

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

    # -- read-only video metadata -------------------------------------

    def video_details(self, video_id: str) -> dict[str, Any] | None:
        """Fetch public metadata/statistics for a single video (read-only)."""

        token = self._authorise()
        query = urllib.parse.urlencode(
            {"part": "snippet,statistics,status", "id": video_id}
        )
        request = urllib.request.Request(
            f"{VIDEOS_URL}?{query}",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise PublicationError(
                f"YouTube video lookup failed with HTTP {exc.code}"
            ) from exc
        items = data.get("items") or []
        return items[0] if items else None

    def channel_videos(self, *, max_results: int = 25) -> list[dict[str, Any]]:
        """List the authorised channel's recent videos (read-only)."""

        token = self._authorise()
        query = urllib.parse.urlencode(
            {
                "part": "snippet,statistics",
                "forMine": "true",
                "type": "video",
                "maxResults": max_results,
                "order": "date",
            }
        )
        request = urllib.request.Request(
            f"https://www.googleapis.com/youtube/v3/search?{query}",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise PublicationError(
                f"YouTube channel video listing failed with HTTP {exc.code}"
            ) from exc
        return data.get("items") or []

    # -- analytics ----------------------------------------------------

    def _require_scope(self, scope: str, purpose: str) -> None:
        granted = self._credentials.has_scope(scope)
        if granted is False:
            raise PublicationError(
                f"{purpose} requires the {scope} scope, which this channel's "
                "credential was not granted. Reconnect the channel with the "
                "required scope enabled."
            )

    def analytics(
        self,
        *,
        start_date: str,
        end_date: str,
        metrics: str = "views,estimatedMinutesWatched,averageViewDuration",
        dimensions: str = "video",
    ) -> list[dict[str, Any]]:
        """Fetch real channel analytics for the authorised account."""

        self._require_scope(SCOPE_YOUTUBE_ANALYTICS, "YouTube Analytics")
        requested = {metric.strip() for metric in metrics.split(",") if metric.strip()}
        monetary = requested & MONETARY_METRICS
        if monetary:
            self._require_scope(
                SCOPE_YOUTUBE_MONETARY,
                f"Monetary analytics ({', '.join(sorted(monetary))})",
            )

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
