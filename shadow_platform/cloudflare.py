"""Cloudflare publishing Worker client.

The production platform keeps rendering, narration and quality control. When
manual publishing mode is active, a finished package is handed to the
``shadow-files`` Worker, which stores it in the dedicated R2 bucket, issues
time-limited signed download links and sends it to the owner's Telegram chat.

This module is only the transport to that Worker:

- every request is signed (HMAC-SHA256 over method, path, timestamp and body
  hash) and the shared secret is never logged or placed in an error message;
- the Telegram bot token stays in the Worker; the production host never needs
  it for Cloudflare-backed delivery;
- the package payload mirrors ``ManualPublishingService`` exactly, so the
  lifecycle states stay the platform's states (no competing publishing system);
- a successful upload is never treated as a successful delivery.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shadow_platform.config import PlatformConfig
from shadow_platform.errors import PlatformError

DEFAULT_LINK_TTL_SECONDS = 7 * 24 * 3600


class CloudflareError(PlatformError):
    """Raised when the Cloudflare Worker cannot be reached or refuses a request."""


@dataclass(frozen=True)
class CloudflareSettings:
    """Resolved Worker settings (never printed with the secret)."""

    endpoint: str
    secret: str = field(repr=False)
    link_ttl_seconds: int = DEFAULT_LINK_TTL_SECONDS

    @property
    def configured(self) -> bool:
        return bool(self.endpoint.strip() and self.secret.strip())

    @classmethod
    def from_config(cls, config: PlatformConfig) -> "CloudflareSettings | None":
        if not config.cloudflare_publishing_url or not config.cloudflare_publishing_secret:
            return None
        settings = cls(
            endpoint=config.cloudflare_publishing_url,
            secret=config.cloudflare_publishing_secret,
            link_ttl_seconds=config.cloudflare_link_ttl_seconds,
        )
        return settings if settings.configured else None

    @property
    def description(self) -> str:
        if self.configured:
            return f"Cloudflare Worker at {self.endpoint}"
        return (
            "Cloudflare delivery is not configured (missing "
            "SHADOW_CLOUDFLARE_PUBLISHING_URL, "
            "SHADOW_CLOUDFLARE_PUBLISHING_SECRET)"
        )


@dataclass(frozen=True)
class CloudflareResult:
    """A Worker delivery result, mapped onto the package lifecycle."""

    status: str
    parts: dict[str, Any]
    links: dict[str, str]
    attempts: int
    error: str | None = None
    duplicate: bool = False
    delivered_at: str | None = None
    published_to_youtube: bool = False
    cleanup_status: str | None = None
    cleanup_error: str | None = None
    cleanup_complete: bool = False
    cleanup_pending: bool = False
    confirmed_at: str | None = None
    confirmed_by: str | None = None
    retention_deadline: str | None = None
    package_age_days: int | None = None
    media_bytes: int | None = None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _content_type(path: str | Path, fallback: str) -> str:
    guessed = mimetypes.guess_type(str(path))[0]
    return guessed or fallback


class CloudflarePublishingClient:
    """Signed client for the ``shadow-files`` Worker."""

    def __init__(self, settings: CloudflareSettings, *, timeout: float = 120.0) -> None:
        if not settings.configured:
            raise CloudflareError(settings.description)
        self.settings = settings
        self._timeout = timeout
        self._base = settings.endpoint.rstrip("/")

    # -- configuration -------------------------------------------------

    @classmethod
    def from_config(
        cls, config: PlatformConfig
    ) -> "CloudflarePublishingClient | None":
        settings = CloudflareSettings.from_config(config)
        return cls(settings) if settings is not None else None

    @property
    def description(self) -> str:
        return self.settings.description

    # -- API -----------------------------------------------------------

    def health(self) -> dict[str, Any]:
        status, payload = self._request("GET", "/health", auth=False)
        if status != 200 or not payload.get("ok"):
            raise CloudflareError(
                f"Cloudflare Worker health check failed (HTTP {status})."
            )
        return payload

    def ensure_package(self, package: Any) -> dict[str, Any]:
        """Create (or re-send) the package record. Idempotent per channel."""

        payload = package_payload(package)
        status, body = self._request("POST", "/v1/packages", json_body=payload)
        if status not in (200, 201):
            raise CloudflareError(
                f"Cloudflare refused the package record (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    _MULTIPART_THRESHOLD = 50 * 1024 * 1024
    _PART_SIZE = 32 * 1024 * 1024

    def _sha256_file(self, file_path: Path) -> str:
        digest = hashlib.sha256()
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def upload_file(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        path: str | Path,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        file_path = Path(path)
        if not file_path.is_file():
            raise CloudflareError(f"{kind} file is missing ({file_path}).")
        total = file_path.stat().st_size
        if total == 0:
            raise CloudflareError(f"{kind} file is empty ({file_path}).")
        ct = content_type or _content_type(file_path, "application/octet-stream")
        if total <= self._MULTIPART_THRESHOLD:
            return self._upload_simple(
                channel_slug=channel_slug,
                package_id=package_id,
                kind=kind,
                file_path=file_path,
                content_type=ct,
            )
        return self._upload_multipart(
            channel_slug=channel_slug,
            package_id=package_id,
            kind=kind,
            file_path=file_path,
            content_type=ct,
            total=total,
        )

    def _upload_simple(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        file_path: Path,
        content_type: str,
    ) -> dict[str, Any]:
        data = file_path.read_bytes()
        digest = _sha256_hex(data)
        query = urllib.parse.urlencode(
            {"channel": channel_slug, "filename": file_path.name}
        )
        status, body = self._request(
            "PUT",
            f"/v1/packages/{package_id}/files/{kind}?{query}",
            body=data,
            content_type=content_type,
            extra_headers={"x-shadow-sha256": digest},
        )
        if status != 200:
            raise CloudflareError(
                f"Cloudflare refused the {kind} upload (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    def init_multipart_upload(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        filename: str | None = None,
        content_type: str | None = None,
        total_bytes: int | None = None,
        sha256: str | None = None,
        part_size: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"channel": channel_slug}
        if filename is not None:
            payload["filename"] = filename
        if content_type is not None:
            payload["content_type"] = content_type
        if total_bytes is not None:
            payload["total_bytes"] = total_bytes
        if sha256 is not None:
            payload["sha256"] = sha256
        if part_size is not None:
            payload["part_size"] = part_size
        status, body = self._request(
            "POST",
            f"/v1/packages/{package_id}/uploads/{kind}/init"
            f"?channel={urllib.parse.quote(channel_slug)}",
            json_body=payload,
        )
        if status not in (200, 201):
            raise CloudflareError(
                f"Cloudflare refused multipart init (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    def upload_multipart_part(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        part_number: int,
        data: bytes,
        upload_id: str,
    ) -> dict[str, Any]:
        digest = _sha256_hex(data)
        status, body = self._request(
            "PUT",
            f"/v1/packages/{package_id}/uploads/{kind}/parts/{part_number}"
            f"?channel={urllib.parse.quote(channel_slug)}"
            f"&upload_id={urllib.parse.quote(upload_id)}",
            body=data,
            content_type="application/octet-stream",
            extra_headers={"x-shadow-sha256": digest},
        )
        if status != 200:
            raise CloudflareError(
                f"Cloudflare refused part {part_number} "
                f"(HTTP {status}: {body.get('error', 'unknown error')})."
            )
        return body

    def list_multipart_parts(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        upload_id: str,
    ) -> dict[str, Any]:
        status, body = self._request(
            "GET",
            f"/v1/packages/{package_id}/uploads/{kind}"
            f"?channel={urllib.parse.quote(channel_slug)}"
            f"&upload_id={urllib.parse.quote(upload_id)}",
        )
        if status != 200:
            raise CloudflareError(
                f"Cloudflare refused multipart list (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    def complete_multipart_upload(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        upload_id: str,
        parts: list[dict[str, Any]],
        final_sha256: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "channel": channel_slug,
            "upload_id": upload_id,
            "parts": parts,
        }
        if final_sha256 is not None:
            payload["final_sha256"] = final_sha256
        status, body = self._request(
            "POST",
            f"/v1/packages/{package_id}/uploads/{kind}/complete"
            f"?channel={urllib.parse.quote(channel_slug)}",
            json_body=payload,
        )
        if status != 200:
            raise CloudflareError(
                f"Cloudflare refused multipart complete (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    def abort_multipart_upload(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        upload_id: str,
    ) -> dict[str, Any]:
        payload = {"channel": channel_slug, "upload_id": upload_id}
        status, body = self._request(
            "POST",
            f"/v1/packages/{package_id}/uploads/{kind}/abort"
            f"?channel={urllib.parse.quote(channel_slug)}",
            json_body=payload,
        )
        if status != 200:
            raise CloudflareError(
                f"Cloudflare refused multipart abort (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    def _upload_multipart(
        self,
        *,
        channel_slug: str,
        package_id: str,
        kind: str,
        file_path: Path,
        content_type: str,
        total: int,
    ) -> dict[str, Any]:
        digest = self._sha256_file(file_path)
        init_body = self.init_multipart_upload(
            channel_slug=channel_slug,
            package_id=package_id,
            kind=kind,
            filename=file_path.name,
            content_type=content_type,
            total_bytes=total,
            sha256=digest,
            part_size=self._PART_SIZE,
        )
        upload_id = init_body["upload_id"]
        part_size = int(init_body.get("part_size") or self._PART_SIZE)
        done = {int(p.get("partNumber")): p for p in (init_body.get("parts") or [])}

        parts_meta: list[dict[str, Any]] = []
        part_number = 1
        offset = 0
        with file_path.open("rb") as handle:
            while offset < total:
                if part_number in done:
                    rec = done[part_number]
                    parts_meta.append(
                        {"partNumber": part_number, "etag": rec["etag"]}
                    )
                    chunk_len = min(part_size, total - offset)
                    handle.seek(offset + chunk_len)
                    offset += chunk_len
                    part_number += 1
                    continue
                chunk_len = min(part_size, total - offset)
                handle.seek(offset)
                chunk = handle.read(chunk_len)
                if not chunk:
                    break
                chunk_digest = _sha256_hex(chunk)
                etag = None
                for _attempt in range(3):
                    try:
                        resp = self.upload_multipart_part(
                            channel_slug=channel_slug,
                            package_id=package_id,
                            kind=kind,
                            part_number=part_number,
                            data=chunk,
                            upload_id=upload_id,
                        )
                        etag = resp["etag"]
                        break
                    except CloudflareError:
                        if _attempt == 2:
                            raise
                        time.sleep(1)
                parts_meta.append({"partNumber": part_number, "etag": etag})
                # Store digest for potential verification; not sent to Worker.
                _ = chunk_digest
                offset += len(chunk)
                part_number += 1

        complete_body = self.complete_multipart_upload(
            channel_slug=channel_slug,
            package_id=package_id,
            kind=kind,
            upload_id=upload_id,
            parts=parts_meta,
            final_sha256=digest,
        )
        return complete_body

    def deliver(
        self, *, channel_slug: str, package_id: str, force: bool = False
    ) -> CloudflareResult:
        query = urllib.parse.urlencode({"channel": channel_slug})
        status, body = self._request(
            "POST",
            f"/v1/packages/{package_id}/deliver?{query}",
            json_body={"force": force},
        )
        # A Telegram refusal is a delivery outcome, not a transport failure:
        # it carries the package status and the parts already confirmed.
        if "status" not in body:
            raise CloudflareError(
                f"Cloudflare delivery failed (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return _result(body)

    def status(self, *, channel_slug: str, package_id: str) -> CloudflareResult:
        query = urllib.parse.urlencode(
            {"channel": channel_slug, "package_id": package_id}
        )
        status, body = self._request("GET", f"/v1/packages?{query}")
        if status != 200:
            raise CloudflareError(
                f"Cloudflare refused the package lookup (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return _result(body)

    def cleanup(
        self, *, channel_slug: str, package_id: str, force: bool = False
    ) -> dict[str, Any]:
        query = urllib.parse.urlencode({"channel": channel_slug, "package_id": package_id})
        status, body = self._request(
            "POST",
            f"/v1/packages/{package_id}/cleanup?{query}",
            json_body={"force": force, "channel": channel_slug, "package_id": package_id},
        )
        if status not in (200, 202) and "cleanup_status" not in body:
            raise CloudflareError(
                f"Cloudflare cleanup failed (HTTP {status}: "
                f"{body.get('error', 'unknown error')})."
            )
        return body

    # -- transport -----------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        json_body: dict[str, Any] | None = None,
        content_type: str | None = None,
        extra_headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        if json_body is not None:
            body = json.dumps(json_body, sort_keys=True).encode("utf-8")
            content_type = "application/json"
        body = body or b""
        pathname = path.split("?", 1)[0]
        url = f"{self._base}{path}"

        headers: dict[str, str] = {"accept": "application/json"}
        if content_type:
            headers["content-type"] = content_type
        if extra_headers:
            headers.update(extra_headers)

        if auth:
            timestamp = str(int(time.time()))
            canonical = "\n".join(
                [method.upper(), pathname, timestamp, _sha256_hex(body)]
            )
            signature = hmac.new(
                self.settings.secret.encode("utf-8"),
                canonical.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            headers["x-shadow-timestamp"] = timestamp
            headers["x-shadow-signature"] = signature

        request = urllib.request.Request(
            url,
            data=body if method.upper() not in {"GET", "HEAD"} else None,
            headers=headers,
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # The URL is safe to name (it holds no secret); the exception may
            # carry a reason, never a credential.
            raise CloudflareError(
                f"Cloudflare Worker at {self._base} is unreachable "
                f"({exc.__class__.__name__}). The package is kept for retry."
            ) from None

        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise CloudflareError(
                f"Cloudflare Worker returned an unreadable response (HTTP {status})."
            ) from None
        if not isinstance(payload, dict):
            raise CloudflareError(
                f"Cloudflare Worker returned an invalid response (HTTP {status})."
            )
        return status, payload


def package_payload(package: Any) -> dict[str, Any]:
    """Serialize a ``PublishingPackage`` for the Worker.

    Only the fields the Worker needs are sent; the platform database remains
    the source of truth for the lifecycle.
    """

    return {
        "channel": {
            "id": package.channel_id,
            "slug": package.channel_slug,
            "name": package.channel_name,
        },
        "package": {
            "package_id": package.package_id,
            "project_id": package.project_id,
            "publication_id": package.publication_id,
            "channel_slug": package.channel_slug,
            "intended_channel": package.intended_channel,
            "status": package.status,
            "title": package.title,
            "description": package.description,
            "hashtags": list(package.hashtags),
            "tags": list(package.tags),
            "category_id": package.category_id,
            "category_name": package.category_name,
            "playlist": package.playlist,
            "recommended_publish_at": (
                package.recommended_publish_at.isoformat()
                if package.recommended_publish_at
                else None
            ),
            "sources": list(package.sources),
            "disclosures": list(package.disclosures),
            "duration_seconds": package.duration_seconds,
            "resolution": package.resolution,
            "video_bytes": package.video_bytes,
            "thumbnail_bytes": package.thumbnail_bytes,
            "video_sha256": package.video_sha256,
            "thumbnail_sha256": package.thumbnail_sha256,
        },
        "telegram_text": package.telegram_text(),
    }


def _result(body: dict[str, Any]) -> CloudflareResult:
    links = body.get("links") or {}
    return CloudflareResult(
        status=str(body.get("status") or "UNKNOWN"),
        parts=body.get("parts") or {},
        links={key: str(value) for key, value in links.items() if value},
        attempts=int(body.get("attempts") or 0),
        error=body.get("error"),
        duplicate=bool(body.get("duplicate")),
        delivered_at=body.get("delivered_at"),
        published_to_youtube=bool(body.get("published_to_youtube")),
        cleanup_status=body.get("cleanup_status"),
        cleanup_error=body.get("cleanup_error"),
        cleanup_complete=bool(body.get("cleanup_complete")),
        cleanup_pending=bool(body.get("cleanup_pending")),
        confirmed_at=body.get("confirmed_at"),
        confirmed_by=body.get("confirmed_by"),
        retention_deadline=body.get("retention_deadline"),
        package_age_days=body.get("package_age_days"),
        media_bytes=body.get("media_bytes"),
    )
