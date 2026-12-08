"""Manual publishing mode: YouTube metadata packages delivered to Telegram.

When ``YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED`` is false, production still
runs end to end, but the finished video is not uploaded. Instead a durable
package is assembled for the channel that produced it and sent to the
owner's Telegram chat: the video, the thumbnail, and every piece of
YouTube metadata needed to publish by hand.

The package is the unit of record. It has its own lifecycle, is unique per
``(channel, project)`` so a retry can never build a second package for the
same video, and it survives process restarts. YouTube credentials, OAuth,
resumable uploads, approval gates and duplicate protection are untouched:
they are simply not reached while the flag is off.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from shadow_platform.audit import PlatformAudit
from shadow_platform.cloudflare import CloudflareError, CloudflarePublishingClient
from shadow_platform.config import PlatformConfig
from shadow_platform.db import iso, utcnow
from shadow_platform.delivery import (
    DeliveryError,
    SignedLinkProvider,
    TelegramDelivery,
    TelegramSettings,
)
from shadow_platform.errors import PublicationError
from shadow_platform.scoping import ChannelScope, require_channel

PRODUCTION_COMPLETE = "PRODUCTION_COMPLETE"
PACKAGE_PREPARING = "PACKAGE_PREPARING"
PACKAGE_READY = "PACKAGE_READY"
TELEGRAM_DELIVERY_PENDING = "TELEGRAM_DELIVERY_PENDING"
TELEGRAM_DELIVERED = "TELEGRAM_DELIVERED"
TELEGRAM_DELIVERY_FAILED = "TELEGRAM_DELIVERY_FAILED"
MANUAL_PUBLICATION_PENDING = "MANUAL_PUBLICATION_PENDING"
MANUALLY_PUBLISHED = "MANUALLY_PUBLISHED"

STATUSES = (
    PRODUCTION_COMPLETE,
    PACKAGE_PREPARING,
    PACKAGE_READY,
    TELEGRAM_DELIVERY_PENDING,
    TELEGRAM_DELIVERED,
    TELEGRAM_DELIVERY_FAILED,
    MANUAL_PUBLICATION_PENDING,
    MANUALLY_PUBLISHED,
)

DELIVERED_STATUSES = {TELEGRAM_DELIVERED, MANUAL_PUBLICATION_PENDING}

# YouTube category ids recommended per channel niche (overridable per channel).
CATEGORY_BY_NICHE: dict[str, tuple[str, str]] = {
    "documentary": ("24", "Entertainment"),
    "football": ("17", "Sports"),
    "general": ("27", "Education"),
}

PLAYLIST_BY_NICHE: dict[str, str] = {
    "documentary": "Shadow Files — Investigations",
    "football": "Shadow Files Football — Analysis",
    "general": "Shadow Files — Explainers",
}

FEATURE_FLAG = "YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED"


@dataclass(frozen=True)
class PublishingPackage:
    package_id: str
    channel_id: str
    project_id: str
    publication_id: str
    render_id: str | None
    status: str
    channel_slug: str
    channel_name: str
    intended_channel: str
    title: str
    description: str
    hashtags: list[str]
    tags: list[str]
    category_id: str
    category_name: str
    playlist: str
    recommended_publish_at: datetime | None
    sources: list[dict[str, Any]]
    disclosures: list[str]
    duration_seconds: float | None
    width: int | None
    height: int | None
    video_path: str
    thumbnail_path: str | None
    video_bytes: int | None
    thumbnail_bytes: int | None
    video_sha256: str | None
    thumbnail_sha256: str | None
    delivery_method: str | None
    delivery_links: list[str]
    video_message_id: int | None
    thumbnail_photo_message_id: int | None
    thumbnail_document_message_id: int | None
    text_message_ids: list[int]
    delivery_attempts: int
    delivered_at: datetime | None
    manual_published_at: datetime | None
    youtube_url: str | None
    error: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def video_filename(self) -> str:
        return Path(self.video_path).name or f"{self.channel_slug}-video.mp4"

    @property
    def thumbnail_filename(self) -> str | None:
        return Path(self.thumbnail_path).name if self.thumbnail_path else None

    @property
    def resolution(self) -> str | None:
        if not self.width or not self.height:
            return None
        return f"{self.width}x{self.height}"

    def summary(self) -> dict[str, Any]:
        """Compact view used in production stage details and CLI output."""

        return {
            "package_id": self.package_id,
            "channel": self.channel_slug,
            "title": self.title,
            "status": self.status,
            "delivery_method": self.delivery_method,
            "delivered_at": self.delivered_at.isoformat() if self.delivered_at else None,
            "error": self.error,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "channel_id": self.channel_id,
            "channel_slug": self.channel_slug,
            "channel_name": self.channel_name,
            "project_id": self.project_id,
            "publication_id": self.publication_id,
            "render_id": self.render_id,
            "status": self.status,
            "intended_channel": self.intended_channel,
            "title": self.title,
            "description": self.description,
            "hashtags": self.hashtags,
            "tags": self.tags,
            "category_id": self.category_id,
            "category_name": self.category_name,
            "playlist": self.playlist,
            "recommended_publish_at": (
                self.recommended_publish_at.isoformat()
                if self.recommended_publish_at
                else None
            ),
            "sources": self.sources,
            "disclosures": self.disclosures,
            "duration_seconds": self.duration_seconds,
            "resolution": self.resolution,
            "video_path": self.video_path,
            "thumbnail_path": self.thumbnail_path,
            "video_bytes": self.video_bytes,
            "thumbnail_bytes": self.thumbnail_bytes,
            "video_sha256": self.video_sha256,
            "thumbnail_sha256": self.thumbnail_sha256,
            "delivery_method": self.delivery_method,
            "delivery_links": self.delivery_links,
            "video_message_id": self.video_message_id,
            "thumbnail_photo_message_id": self.thumbnail_photo_message_id,
            "thumbnail_document_message_id": self.thumbnail_document_message_id,
            "text_message_ids": self.text_message_ids,
            "delivery_attempts": self.delivery_attempts,
            "delivered_at": self.delivered_at.isoformat() if self.delivered_at else None,
            "manual_published_at": (
                self.manual_published_at.isoformat()
                if self.manual_published_at
                else None
            ),
            "youtube_url": self.youtube_url,
            "error": self.error,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    def telegram_text(self) -> str:
        """The human-readable package sent as Telegram messages."""

        lines = [
            "SHADOW FILES — MANUAL PUBLISHING PACKAGE",
            "",
            f"Intended channel: {self.intended_channel}",
            f"Package: {self.package_id}",
            f"Publication: {self.publication_id}",
            "",
            "TITLE",
            self.title or "(none)",
            "",
            "DESCRIPTION",
            self.description or "(none)",
            "",
            "HASHTAGS",
            " ".join(self.hashtags) or "(none)",
            "",
            "YOUTUBE TAGS",
            ", ".join(self.tags) or "(none)",
            "",
            "CATEGORY",
            f"{self.category_id} — {self.category_name}",
            "",
            "PLAYLIST",
            self.playlist or "(none)",
            "",
            "RECOMMENDED PUBLISH TIME",
            _publish_time_label(self.recommended_publish_at),
            "",
            "VIDEO",
            f"{self.video_filename} — {self.duration_seconds or 0:.1f}s, "
            f"{self.resolution or 'unknown resolution'}",
        ]
        if self.thumbnail_filename:
            lines.extend(["", "THUMBNAIL", self.thumbnail_filename])
        lines.extend(["", "SOURCES"])
        if self.sources:
            for source in self.sources:
                publisher = source.get("publisher") or "unknown publisher"
                uri = source.get("uri") or ""
                suffix = f" — {uri}" if uri else ""
                lines.append(f"- {source.get('title') or 'untitled'} ({publisher}){suffix}")
        else:
            lines.append("- No documents are linked to this project.")
        lines.extend(["", "DISCLOSURES"])
        lines.extend([f"- {item}" for item in self.disclosures])
        if self.delivery_links:
            lines.extend(["", "DOWNLOAD LINKS"])
            lines.extend(self.delivery_links)
        lines.extend(
            [
                "",
                "STATUS",
                f"{self.status}. This video has NOT been published to YouTube. "
                f"Autonomous publishing is disabled ({FEATURE_FLAG}=false).",
                "Publish it manually, then record the result with:",
                "python -m shadow_platform package --channel "
                f"{self.channel_slug} --package {self.package_id} "
                f"--action mark-published --youtube-url <url>",
            ]
        )
        return "\n".join(lines)


def _publish_time_label(value: datetime | None) -> str:
    if value is None:
        return "(not scheduled)"
    return f"{value.strftime('%Y-%m-%d %H:%M UTC')} ({value.strftime('%A')})"


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hashtags(tags: list[str], channel_name: str) -> list[str]:
    base = ["#" + "".join(part for part in channel_name.split() if part)]
    seen = {base[0].lower()}
    for tag in tags:
        candidate = "#" + "".join(part for part in tag.title().split() if part)
        candidate = candidate.replace("-", "")
        if len(candidate) < 3 or candidate.lower() in seen:
            continue
        seen.add(candidate.lower())
        base.append(candidate)
    return base[:10]


class ManualPublishingService:
    """Build, deliver, retry and record manual publishing packages."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        config: PlatformConfig,
        *,
        actor: str = "system",
        delivery: TelegramDelivery | None = None,
        link_provider: SignedLinkProvider | None = None,
        cloud: CloudflarePublishingClient | None = None,
    ) -> None:
        self._connection = connection
        self._config = config
        self._actor = actor
        self.audit = PlatformAudit(connection)
        self.settings = TelegramSettings.from_config(config)
        # When a Cloudflare Worker is configured the package is stored in R2
        # and delivered by the Worker (which holds the Telegram credentials).
        self.cloud = (
            cloud
            if cloud is not None
            else CloudflarePublishingClient.from_config(config)
        )
        self._delivery = delivery
        self._links = (
            link_provider
            if link_provider is not None
            else SignedLinkProvider.from_config(config)
        )

    # -- construction -------------------------------------------------

    def prepare(self, scope: ChannelScope, publication_id: str) -> PublishingPackage:
        """Assemble the package for an existing publication (idempotent)."""

        require_channel(self._connection, scope.channel_id)
        publication = self._connection.execute(
            "SELECT * FROM publications WHERE publication_id = ? AND channel_id = ?",
            (publication_id, scope.channel_id),
        ).fetchone()
        if publication is None:
            raise PublicationError(
                f"Publication '{publication_id}' does not exist in this channel."
            )

        existing = self._find(scope, publication["project_id"])
        if existing is not None:
            return existing

        payload = json.loads(publication["payload"] or "{}")
        render = None
        if publication["render_id"]:
            render = self._connection.execute(
                "SELECT * FROM renders WHERE render_id = ? AND channel_id = ?",
                (publication["render_id"], scope.channel_id),
            ).fetchone()

        video_path = payload.get("video_path") or (render["path"] if render else None)
        if not video_path or not Path(video_path).is_file():
            raise PublicationError(
                "A publishing package requires the completed video file, which "
                f"is missing ({video_path!r})."
            )

        channel_row = self._connection.execute(
            "SELECT * FROM channels WHERE channel_id = ?", (scope.channel_id,)
        ).fetchone()
        if channel_row is None:  # pragma: no cover - require_channel covers it
            raise PublicationError("Channel does not exist.")

        settings = self._settings(scope.channel_id)
        niche = channel_row["niche"]
        category_id, category_name = CATEGORY_BY_NICHE.get(
            niche, CATEGORY_BY_NICHE["general"]
        )
        category_id = settings.get("youtube_category_id", category_id)
        category_name = settings.get("youtube_category_name", category_name)
        playlist = settings.get(
            "youtube_playlist", PLAYLIST_BY_NICHE.get(niche, PLAYLIST_BY_NICHE["general"])
        )

        tags = [str(tag) for tag in payload.get("tags") or []]
        title = payload.get("title") or self._project_title(scope, publication["project_id"])
        script_body = self._script_body(scope, publication["project_id"])
        sources = list(script_body.get("sources") or [])
        disclosures = self._disclosures(niche)
        hashtags = _hashtags(tags, channel_row["name"])

        description = self._compose_description(
            payload.get("description") or "",
            hashtags=hashtags,
            sources=sources,
            disclosures=disclosures,
        )

        thumbnail_path = payload.get("thumbnail_path") or self._find_thumbnail(
            channel_row["slug"], publication["project_id"]
        )

        now = utcnow()
        package_id = str(uuid4())
        record = {
            "package_id": package_id,
            "channel_id": scope.channel_id,
            "project_id": publication["project_id"],
            "publication_id": publication_id,
            "render_id": publication["render_id"],
            "status": PACKAGE_PREPARING,
            "channel_slug": channel_row["slug"],
            "channel_name": channel_row["name"],
            "intended_channel": (
                f"{channel_row['name']} ({channel_row['slug']}, {niche})"
            ),
            "title": title,
            "description": description,
            "hashtags": json.dumps(hashtags),
            "tags": json.dumps(tags),
            "category_id": str(category_id),
            "category_name": category_name,
            "playlist": playlist,
            "recommended_publish_at": iso(self._recommended_publish_at(settings)),
            "sources": json.dumps(sources, sort_keys=True),
            "disclosures": json.dumps(disclosures),
            "duration_seconds": (
                render["duration_seconds"] if render else payload.get("duration_seconds")
            ),
            "width": render["width"] if render else None,
            "height": render["height"] if render else None,
            "video_path": str(video_path),
            "thumbnail_path": str(thumbnail_path) if thumbnail_path else None,
            "video_bytes": Path(video_path).stat().st_size,
            "thumbnail_bytes": (
                Path(thumbnail_path).stat().st_size if thumbnail_path else None
            ),
            "video_sha256": _sha256(video_path),
            "thumbnail_sha256": _sha256(thumbnail_path) if thumbnail_path else None,
            "created_at": iso(now),
            "updated_at": iso(now),
        }

        columns = ", ".join(record)
        placeholders = ", ".join("?" for _ in record)
        try:
            self._connection.execute(
                f"INSERT INTO publishing_packages ({columns}) VALUES ({placeholders})",
                list(record.values()),
            )
            self._connection.commit()
        except sqlite3.IntegrityError:
            existing = self._find(scope, publication["project_id"])
            if existing is None:  # pragma: no cover - defensive
                raise
            return existing

        self._set(package_id, status=PACKAGE_READY)
        self.audit.record(
            actor=self._actor,
            action="package.prepare",
            target=package_id,
            channel_id=scope.channel_id,
            detail={
                "publication_id": publication_id,
                "video_bytes": record["video_bytes"],
                "thumbnail": bool(thumbnail_path),
            },
        )
        return self.get(scope, package_id)

    # -- delivery -----------------------------------------------------

    def deliver(
        self,
        scope: ChannelScope,
        package_id: str,
        *,
        force: bool = False,
        await_manual: bool = True,
    ) -> PublishingPackage:
        """Send the package to Telegram and record the confirmed result.

        Retrying a failed delivery only sends the parts that Telegram has
        not already confirmed, so the video is never re-uploaded because a
        later metadata message failed.
        """

        package = self.get(scope, package_id)
        if package.status in DELIVERED_STATUSES and not force:
            return package
        if package.status == MANUALLY_PUBLISHED and not force:
            return package

        if self.cloud is not None:
            return self._deliver_via_cloud(
                scope,
                package_id,
                package=package,
                force=force,
                await_manual=await_manual,
            )

        if not self.settings.configured:
            self._set(
                package_id,
                status=TELEGRAM_DELIVERY_PENDING,
                error=self.settings.description + "; package stored for retry.",
            )
            return self.get(scope, package_id)

        self._set(
            package_id,
            status=TELEGRAM_DELIVERY_PENDING,
            delivery_attempts=package.delivery_attempts + 1,
            error=None,
        )
        package = self.get(scope, package_id)

        try:
            delivery = self._delivery or TelegramDelivery(self.settings)
            self._send_parts(delivery, package)
        except DeliveryError as exc:
            self._set(package_id, status=TELEGRAM_DELIVERY_FAILED, error=str(exc))
            self.audit.record(
                actor=self._actor,
                action="package.deliver",
                target=package_id,
                channel_id=scope.channel_id,
                result=TELEGRAM_DELIVERY_FAILED,
                detail={"error": str(exc), "attempt": package.delivery_attempts + 1},
            )
            return self.get(scope, package_id)

        self._set(
            package_id,
            status=TELEGRAM_DELIVERED,
            delivered_at=utcnow(),
            error=None,
        )
        self.audit.record(
            actor=self._actor,
            action="package.deliver",
            target=package_id,
            channel_id=scope.channel_id,
            detail={"attempt": package.delivery_attempts + 1},
        )
        if await_manual:
            self._set(package_id, status=MANUAL_PUBLICATION_PENDING)
            self.audit.record(
                actor=self._actor,
                action="package.await_manual_publication",
                target=package_id,
                channel_id=scope.channel_id,
            )
        return self.get(scope, package_id)

    def _send_parts(
        self, delivery: TelegramDelivery, package: PublishingPackage
    ) -> None:
        """Send every part that Telegram has not already confirmed.

        Each confirmed message id is persisted immediately, so a failure on
        one part never causes a later retry to re-send the confirmed parts.
        """

        links: list[str] = []

        # 1. the video, as a document when Telegram accepts the size
        if package.video_message_id is None:
            if delivery.video_within_limit(package.video_path):
                receipt = delivery.send_document(
                    package.video_path,
                    caption=f"{package.title} — {package.channel_name}",
                    filename=package.video_filename,
                )
                self._set(
                    package.package_id,
                    video_message_id=receipt.message_id,
                    delivery_method="document",
                    error=None,
                )
            else:
                if self._links is None:
                    raise DeliveryError(
                        f"Video is {package.video_bytes} bytes, above the Telegram "
                        f"document limit of {self.settings.max_document_bytes} bytes, "
                        "and no download link provider is configured. Set "
                        "SHADOW_DELIVERY_LINK_BASE_URL and SHADOW_DELIVERY_LINK_SECRET "
                        "to serve an expiring, signed download link."
                    )
                links.append(self._links.link(package.package_id, package.video_filename))
                if package.thumbnail_filename:
                    links.append(
                        self._links.link(package.package_id, package.thumbnail_filename)
                    )
                receipt = delivery.send_message(
                    "\n".join(
                        [
                            f"{package.title} — {package.channel_name}",
                            "",
                            f"The video is {package.video_bytes} bytes, above "
                            f"Telegram's {self.settings.max_document_bytes}-byte "
                            "document limit. Download it from the signed, expiring "
                            "links below:",
                            "",
                            *links,
                        ]
                    )
                )[-1]
                self._set(
                    package.package_id,
                    video_message_id=receipt.message_id,
                    delivery_method="link",
                    delivery_links=json.dumps(links),
                    error=None,
                )

        # 2. the thumbnail: as an image and as the original document
        if package.thumbnail_path and package.thumbnail_photo_message_id is None:
            receipt = delivery.send_photo(package.thumbnail_path)
            self._set(
                package.package_id,
                thumbnail_photo_message_id=receipt.message_id,
            )
        if package.thumbnail_path and package.thumbnail_document_message_id is None:
            receipt = delivery.send_document(
                package.thumbnail_path,
                caption=f"Thumbnail — {package.channel_name}",
                filename=package.thumbnail_filename,
            )
            self._set(
                package.package_id,
                thumbnail_document_message_id=receipt.message_id,
            )

        # 3. the metadata package itself
        if not package.text_message_ids:
            receipts = delivery.send_message(package.telegram_text())
            self._set(
                package.package_id,
                text_message_ids=json.dumps(
                    [receipt.message_id for receipt in receipts]
                ),
            )

    # -- Cloudflare handoff -------------------------------------------

    def _deliver_via_cloud(
        self,
        scope: ChannelScope,
        package_id: str,
        *,
        package: PublishingPackage,
        force: bool,
        await_manual: bool,
    ) -> PublishingPackage:
        """Hand the package to the Cloudflare Worker (R2 + Telegram delivery).

        The Worker stores the package in the dedicated R2 bucket, signs
        time-limited download links and sends the parts to Telegram. The
        lifecycle remains the platform's: only a confirmed delivery moves the
        package to ``TELEGRAM_DELIVERED``. Any transport, authentication or
        Telegram problem is recorded verbatim on the package so a retry can
        resume without losing the render or the publication.
        """

        attempt = package.delivery_attempts + 1
        self._set(
            package_id,
            status=TELEGRAM_DELIVERY_PENDING,
            delivery_attempts=attempt,
            error=None,
        )

        try:
            stored = self.cloud.ensure_package(package)
            already = stored.get("files") or {}
            for kind, path, content_type, digest in self._cloud_files(package):
                if (already.get(kind) or {}).get("sha256") == digest:
                    continue
                self.cloud.upload_file(
                    channel_slug=package.channel_slug,
                    package_id=package_id,
                    kind=kind,
                    path=path,
                    content_type=content_type,
                )
            result = self.cloud.deliver(
                channel_slug=package.channel_slug,
                package_id=package_id,
                force=force,
            )
        except CloudflareError as exc:
            message = f"Cloudflare delivery blocked: {exc}"
            self._set(package_id, status=TELEGRAM_DELIVERY_FAILED, error=message)
            self.audit.record(
                actor=self._actor,
                action="package.deliver",
                target=package_id,
                channel_id=scope.channel_id,
                result=TELEGRAM_DELIVERY_FAILED,
                detail={
                    "error": message,
                    "attempt": attempt,
                    "transport": "cloudflare",
                },
            )
            return self.get(scope, package_id)

        parts = result.parts or {}
        video = parts.get("video") or {}
        photo = parts.get("thumbnail_photo") or {}
        document = parts.get("thumbnail_document") or {}
        metadata_ids = (parts.get("metadata") or {}).get("message_ids") or []
        links = list((result.links or {}).values())
        self._set(
            package_id,
            video_message_id=video.get("message_id"),
            thumbnail_photo_message_id=photo.get("message_id"),
            thumbnail_document_message_id=document.get("message_id"),
            text_message_ids=json.dumps([int(item) for item in metadata_ids]),
            delivery_method=video.get("method"),
            delivery_links=json.dumps(links),
            error=result.error,
        )

        if result.status in DELIVERED_STATUSES:
            self._set(
                package_id,
                status=TELEGRAM_DELIVERED,
                delivered_at=utcnow(),
                error=None,
            )
            self.audit.record(
                actor=self._actor,
                action="package.deliver",
                target=package_id,
                channel_id=scope.channel_id,
                detail={
                    "attempt": attempt,
                    "transport": "cloudflare",
                    "delivery_method": video.get("method"),
                    "links": len(links),
                },
            )
            if await_manual:
                self._set(package_id, status=MANUAL_PUBLICATION_PENDING)
                self.audit.record(
                    actor=self._actor,
                    action="package.await_manual_publication",
                    target=package_id,
                    channel_id=scope.channel_id,
                )
        else:
            reason = result.error or "delivery was not confirmed"
            self._set(
                package_id,
                status=TELEGRAM_DELIVERY_FAILED,
                error=f"Cloudflare delivery failed: {reason}",
            )
            self.audit.record(
                actor=self._actor,
                action="package.deliver",
                target=package_id,
                channel_id=scope.channel_id,
                result=TELEGRAM_DELIVERY_FAILED,
                detail={"error": reason, "attempt": attempt, "transport": "cloudflare"},
            )
        return self.get(scope, package_id)

    def _cloud_files(
        self, package: PublishingPackage
    ) -> list[tuple[str, str, str, str | None]]:
        """Files handed to the Worker, with the digest used to skip re-uploads."""

        files: list[tuple[str, str, str, str | None]] = []
        if package.video_path:
            files.append(
                ("video", package.video_path, "video/mp4", package.video_sha256)
            )
        if package.thumbnail_path:
            suffix = Path(package.thumbnail_path).suffix.lower()
            content_type = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }.get(suffix, "image/png")
            files.append(
                (
                    "thumbnail",
                    package.thumbnail_path,
                    content_type,
                    package.thumbnail_sha256,
                )
            )
        return files

    # -- manual outcome -----------------------------------------------

    def mark_published(
        self,
        scope: ChannelScope,
        package_id: str,
        *,
        actor: str,
        youtube_url: str | None = None,
        note: str = "",
    ) -> PublishingPackage:
        """Record that a human published the video. Never implies upload."""

        package = self.get(scope, package_id)
        self._set(
            package_id,
            status=MANUALLY_PUBLISHED,
            manual_published_at=utcnow(),
            youtube_url=youtube_url,
        )
        self.audit.record(
            actor=actor,
            action="package.mark_published",
            target=package_id,
            channel_id=scope.channel_id,
            detail={
                "youtube_url": youtube_url,
                "note": note,
                "previous_status": package.status,
                "telegram_delivered": package.delivered_at is not None,
            },
        )
        return self.get(scope, package_id)

    # -- reads ---------------------------------------------------------

    def get(self, scope: ChannelScope, package_id: str) -> PublishingPackage:
        row = self._connection.execute(
            "SELECT * FROM publishing_packages WHERE package_id = ? AND channel_id = ?",
            (package_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PublicationError(
                f"Publishing package '{package_id}' does not exist in this channel."
            )
        return _row_to_package(row)

    def find_by_project(
        self, scope: ChannelScope, project_id: str
    ) -> PublishingPackage | None:
        return self._find(scope, project_id)

    def list_packages(
        self, scope: ChannelScope, *, limit: int = 50, status: str | None = None
    ) -> list[PublishingPackage]:
        if status is None:
            rows = self._connection.execute(
                "SELECT * FROM publishing_packages WHERE channel_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (scope.channel_id, limit),
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM publishing_packages WHERE channel_id = ? AND status = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (scope.channel_id, status, limit),
            ).fetchall()
        return [_row_to_package(row) for row in rows]

    def pending_delivery(self, scope: ChannelScope) -> list[PublishingPackage]:
        """Packages that were never confirmed delivered, for resend."""

        rows = self._connection.execute(
            "SELECT * FROM publishing_packages WHERE channel_id = ? AND "
            "(delivered_at IS NULL OR status = ?) "
            "ORDER BY created_at DESC",
            (scope.channel_id, TELEGRAM_DELIVERY_FAILED),
        ).fetchall()
        return [_row_to_package(row) for row in rows]

    # -- internals -----------------------------------------------------

    def _find(self, scope: ChannelScope, project_id: str) -> PublishingPackage | None:
        row = self._connection.execute(
            "SELECT * FROM publishing_packages WHERE channel_id = ? AND project_id = ?",
            (scope.channel_id, project_id),
        ).fetchone()
        return _row_to_package(row) if row else None

    def _settings(self, channel_id: str) -> dict[str, str]:
        rows = self._connection.execute(
            "SELECT key, value FROM channel_settings WHERE channel_id = ?",
            (channel_id,),
        ).fetchall()
        return {row["key"]: row["value"] for row in rows}

    def _project_title(self, scope: ChannelScope, project_id: str) -> str:
        row = self._connection.execute(
            "SELECT title, topic FROM content_projects WHERE project_id = ? AND channel_id = ?",
            (project_id, scope.channel_id),
        ).fetchone()
        if row is None:
            return ""
        return row["title"] or row["topic"] or ""

    def _script_body(self, scope: ChannelScope, project_id: str) -> dict[str, Any]:
        row = self._connection.execute(
            "SELECT body FROM scripts WHERE channel_id = ? AND project_id = ? "
            "ORDER BY version DESC LIMIT 1",
            (scope.channel_id, project_id),
        ).fetchone()
        return json.loads(row["body"]) if row else {}

    def _find_thumbnail(self, slug: str, project_id: str) -> Path | None:
        directory = self._config.storage_root / slug / "thumbnails" / project_id
        if not directory.is_dir():
            return None
        candidates = sorted(
            path for path in directory.iterdir() if path.suffix.lower() == ".png"
        )
        return candidates[0] if candidates else None

    def _disclosures(self, niche: str) -> list[str]:
        disclosures = [
            "Narration, script and visuals were produced automatically by Shadow "
            "Files from the sources listed above.",
            "Allegations and unverified statements are labelled as allegations or "
            "unverified in the narration.",
            "This video has not been published automatically; a human publishes it.",
        ]
        if niche == "football":
            disclosures.append(
                "No match footage is used; visuals are original scene cards."
            )
        return disclosures

    def _compose_description(
        self,
        base: str,
        *,
        hashtags: list[str],
        sources: list[dict[str, Any]],
        disclosures: list[str],
    ) -> str:
        parts = [base.strip()] if base.strip() else []
        if hashtags:
            parts.append(" ".join(hashtags))
        if sources:
            lines = ["Sources:"]
            for source in sources:
                publisher = source.get("publisher") or "unknown publisher"
                uri = source.get("uri") or ""
                suffix = f" — {uri}" if uri else ""
                lines.append(
                    f"- {source.get('title') or 'untitled'} ({publisher}){suffix}"
                )
            parts.append("\n".join(lines))
        if disclosures:
            parts.append("Disclosure: " + " ".join(disclosures))
        return "\n\n".join(parts)

    def _recommended_publish_at(self, settings: dict[str, str]) -> datetime:
        hour, minute = 18, 0
        raw = settings.get("recommended_publish_hour", "18:00")
        try:
            hour_raw, minute_raw = raw.split(":", 1)
            hour, minute = int(hour_raw), int(minute_raw)
        except (ValueError, AttributeError):
            hour, minute = 18, 0
        hour = min(max(hour, 0), 23)
        minute = min(max(minute, 0), 59)
        target = (utcnow() + timedelta(days=1)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        return target

    def _set(self, package_id: str, **fields: Any) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = [
            iso(value) if isinstance(value, datetime) else value
            for value in fields.values()
        ]
        values.append(iso(utcnow()))
        values.append(package_id)
        self._connection.execute(
            f"UPDATE publishing_packages SET {assignments}, updated_at = ? "
            "WHERE package_id = ?",
            values,
        )
        self._connection.commit()


def _row_to_package(row: sqlite3.Row) -> PublishingPackage:
    return PublishingPackage(
        package_id=row["package_id"],
        channel_id=row["channel_id"],
        project_id=row["project_id"],
        publication_id=row["publication_id"],
        render_id=row["render_id"],
        status=row["status"],
        channel_slug=row["channel_slug"],
        channel_name=row["channel_name"],
        intended_channel=row["intended_channel"],
        title=row["title"],
        description=row["description"],
        hashtags=json.loads(row["hashtags"] or "[]"),
        tags=json.loads(row["tags"] or "[]"),
        category_id=row["category_id"],
        category_name=row["category_name"],
        playlist=row["playlist"],
        recommended_publish_at=(
            datetime.fromisoformat(row["recommended_publish_at"])
            if row["recommended_publish_at"]
            else None
        ),
        sources=json.loads(row["sources"] or "[]"),
        disclosures=json.loads(row["disclosures"] or "[]"),
        duration_seconds=row["duration_seconds"],
        width=row["width"],
        height=row["height"],
        video_path=row["video_path"],
        thumbnail_path=row["thumbnail_path"],
        video_bytes=row["video_bytes"],
        thumbnail_bytes=row["thumbnail_bytes"],
        video_sha256=row["video_sha256"],
        thumbnail_sha256=row["thumbnail_sha256"],
        delivery_method=row["delivery_method"],
        delivery_links=json.loads(row["delivery_links"] or "[]"),
        video_message_id=row["video_message_id"],
        thumbnail_photo_message_id=row["thumbnail_photo_message_id"],
        thumbnail_document_message_id=row["thumbnail_document_message_id"],
        text_message_ids=json.loads(row["text_message_ids"] or "[]"),
        delivery_attempts=int(row["delivery_attempts"] or 0),
        delivered_at=(
            datetime.fromisoformat(row["delivered_at"]) if row["delivered_at"] else None
        ),
        manual_published_at=(
            datetime.fromisoformat(row["manual_published_at"])
            if row["manual_published_at"]
            else None
        ),
        youtube_url=row["youtube_url"],
        error=row["error"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )
