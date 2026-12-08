"""Publication gate.

Publishing requires, in order: a completed render, a passing quality
report, human approval by an authorised role, a usable channel
credential, and a publication record that is not already published. The
unique constraint on ``(channel_id, project_id)`` makes a duplicate
upload of the same production impossible at the database level.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from shadow_platform.audit import PlatformAudit
from shadow_platform.config import PlatformConfig
from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PublicationError
from shadow_platform.scoping import ChannelScope
from shadow_platform.youtube import UploadRequest, YouTubeClient

AWAITING_APPROVAL = "AWAITING_APPROVAL"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
UPLOADING = "UPLOADING"
UPLOADED = "UPLOADED"
SCHEDULED = "SCHEDULED"
PUBLISHED = "PUBLISHED"
FAILED = "FAILED"
BLOCKED = "BLOCKED"

APPROVER_ROLES = {"owner", "admin", "producer"}


@dataclass(frozen=True)
class Publication:
    publication_id: str
    channel_id: str
    project_id: str
    render_id: str | None
    status: str
    approved_by: str | None
    approved_at: datetime | None
    scheduled_for: datetime | None
    published_at: datetime | None
    youtube_video_id: str | None
    payload: dict[str, Any]
    error: str | None
    created_at: datetime
    updated_at: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "publication_id": self.publication_id,
            "channel_id": self.channel_id,
            "project_id": self.project_id,
            "render_id": self.render_id,
            "status": self.status,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "scheduled_for": self.scheduled_for.isoformat() if self.scheduled_for else None,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "youtube_video_id": self.youtube_video_id,
            "payload": self.payload,
            "error": self.error,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class PublicationService:
    def __init__(
        self,
        connection: sqlite3.Connection,
        config: PlatformConfig,
        *,
        actor: str = "system",
    ) -> None:
        self._connection = connection
        self._config = config
        self._actor = actor
        self.audit = PlatformAudit(connection)

    # -- creation -----------------------------------------------------

    def request(
        self,
        scope: ChannelScope,
        *,
        project_id: str,
        render_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        scheduled_for: datetime | None = None,
        thumbnail_path: str | None = None,
    ) -> Publication:
        """Create the one publication record for this channel and project."""

        existing = self._find(scope, project_id)
        if existing is not None:
            return existing

        render = self._render(scope, project_id, render_id)
        if render is None:
            raise PublicationError(
                "A publication requires a completed render for this project."
            )

        report = json.loads(render["quality_report"] or "{}")
        if report.get("overall") != "PASS":
            raise PublicationError(
                "Quality control has not passed for this render "
                f"(overall={report.get('overall')}). Publication is blocked."
            )

        payload = {
            "title": title or "",
            "description": description or "",
            "tags": tags or [],
            "video_path": render["path"],
            "thumbnail_path": thumbnail_path,
            "duration_seconds": render["duration_seconds"],
            "scheduled_for": scheduled_for.isoformat() if scheduled_for else None,
            "quality_report": report,
        }

        now = utcnow()
        publication_id = str(uuid4())
        try:
            self._connection.execute(
                """
                INSERT INTO publications (
                    publication_id, channel_id, project_id, render_id, status,
                    scheduled_for, payload, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    publication_id,
                    scope.channel_id,
                    project_id,
                    render["render_id"],
                    AWAITING_APPROVAL,
                    iso(scheduled_for) if scheduled_for else None,
                    json.dumps(payload, sort_keys=True),
                    iso(now),
                    iso(now),
                ),
            )
            self._connection.commit()
        except sqlite3.IntegrityError:
            existing = self._find(scope, project_id)
            if existing is None:  # pragma: no cover - defensive
                raise
            return existing

        self.audit.record(
            actor=self._actor,
            action="publication.request",
            target=publication_id,
            channel_id=scope.channel_id,
            detail={"project_id": project_id, "render_id": render["render_id"]},
        )
        return self.get(scope, publication_id)

    def approve(
        self,
        scope: ChannelScope,
        publication_id: str,
        *,
        actor: str,
        role: str,
    ) -> Publication:
        if role not in APPROVER_ROLES:
            raise PublicationError(
                f"Role '{role}' may not approve publication. Allowed: "
                f"{', '.join(sorted(APPROVER_ROLES))}"
            )
        publication = self.get(scope, publication_id)
        if publication.status != AWAITING_APPROVAL:
            raise PublicationError(
                f"Publication is {publication.status}, not {AWAITING_APPROVAL}."
            )
        self._update(
            publication_id,
            status=APPROVED,
            approved_by=actor,
            approved_at=utcnow(),
        )
        self.audit.record(
            actor=actor,
            action="publication.approve",
            target=publication_id,
            channel_id=scope.channel_id,
            detail={"role": role},
        )
        return self.get(scope, publication_id)

    def reject(
        self,
        scope: ChannelScope,
        publication_id: str,
        *,
        actor: str,
        reason: str = "",
    ) -> Publication:
        self.get(scope, publication_id)
        self._update(publication_id, status=REJECTED, error=reason or None)
        self.audit.record(
            actor=actor,
            action="publication.reject",
            target=publication_id,
            channel_id=scope.channel_id,
            result="REJECTED",
            detail={"reason": reason},
        )
        return self.get(scope, publication_id)

    # -- upload -------------------------------------------------------

    def publish(
        self,
        scope: ChannelScope,
        publication_id: str,
        *,
        actor: str,
        privacy_status: str = "private",
        thumbnail_path: str | None = None,
    ) -> Publication:
        publication = self.get(scope, publication_id)

        if publication.status == PUBLISHED and publication.youtube_video_id:
            # idempotent: never upload the same production twice
            return publication
        if publication.status not in {APPROVED, FAILED}:
            raise PublicationError(
                f"Publication must be approved before upload (status={publication.status})."
            )

        # Manual publishing mode. This gate sits before any credential load,
        # token refresh or network call, so a connected OAuth account can
        # never reactivate autonomous uploads while the flag is off.
        if not self._config.autonomous_publishing_enabled:
            raise PublicationError(
                "Autonomous YouTube publishing is disabled "
                "(YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=false). The production "
                "is delivered to Telegram as a manual publishing package "
                "instead; see docs/MANUAL_PUBLISHING.md."
            )

        video_path = publication.payload.get("video_path")
        if not video_path:
            raise PublicationError("Publication payload has no video path.")

        slug_row = self._connection.execute(
            "SELECT slug FROM channels WHERE channel_id = ?", (scope.channel_id,)
        ).fetchone()
        if slug_row is None:
            raise PublicationError("Channel does not exist.")

        credentials = YouTubeClient.load_credentials(self._config, slug_row["slug"])
        if credentials is None:
            raise PublicationError(
                "This channel has no authorised YouTube credentials. Run "
                "`python -m shadow_platform connect youtube --channel "
                f"{slug_row['slug']}` (see docs/YOUTUBE_OAUTH_SETUP.md) so "
                f"{YouTubeClient.credential_path(self._config, slug_row['slug'])} "
                "exists, then retry."
            )

        self._update(publication_id, status=UPLOADING)

        client = YouTubeClient(self._config, credentials)
        request = UploadRequest(
            video_path=video_path,
            title=publication.payload.get("title") or "Untitled Shadow Files video",
            description=publication.payload.get("description") or "",
            tags=tuple(publication.payload.get("tags") or ()),
            privacy_status=privacy_status,
            thumbnail_path=thumbnail_path,
            publish_at=publication.scheduled_for,
        )
        result = client.upload(request)

        if not result.success:
            self._update(publication_id, status=FAILED, error=result.error)
            self.audit.record(
                actor=actor,
                action="publication.upload",
                target=publication_id,
                channel_id=scope.channel_id,
                result="FAILED",
                detail={"error": result.error},
            )
            raise PublicationError(f"YouTube upload failed: {result.error}")

        self._update(
            publication_id,
            status=PUBLISHED if privacy_status == "public" else UPLOADED,
            youtube_video_id=result.video_id,
            published_at=result.uploaded_at,
            error=None,
        )
        self.audit.record(
            actor=actor,
            action="publication.upload",
            target=publication_id,
            channel_id=scope.channel_id,
            detail={
                "video_id": result.video_id,
                "thumbnail_uploaded": result.thumbnail_uploaded,
            },
        )
        return self.get(scope, publication_id)

    # -- reads --------------------------------------------------------

    def get(self, scope: ChannelScope, publication_id: str) -> Publication:
        row = self._connection.execute(
            "SELECT * FROM publications WHERE publication_id = ? AND channel_id = ?",
            (publication_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PublicationError(
                f"Publication '{publication_id}' does not exist in this channel."
            )
        return _row_to_publication(row)

    def list_publications(
        self, scope: ChannelScope, *, limit: int = 50
    ) -> list[Publication]:
        rows = self._connection.execute(
            "SELECT * FROM publications WHERE channel_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (scope.channel_id, limit),
        ).fetchall()
        return [_row_to_publication(row) for row in rows]

    # -- internals ----------------------------------------------------

    def _find(self, scope: ChannelScope, project_id: str) -> Publication | None:
        row = self._connection.execute(
            "SELECT * FROM publications WHERE channel_id = ? AND project_id = ?",
            (scope.channel_id, project_id),
        ).fetchone()
        return _row_to_publication(row) if row else None

    def _render(self, scope: ChannelScope, project_id: str, render_id: str | None):
        if render_id is not None:
            return self._connection.execute(
                "SELECT * FROM renders WHERE render_id = ? AND channel_id = ?",
                (render_id, scope.channel_id),
            ).fetchone()
        return self._connection.execute(
            "SELECT * FROM renders WHERE channel_id = ? AND project_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (scope.channel_id, project_id),
        ).fetchone()

    def _update(self, publication_id: str, **fields: Any) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = []
        for key, value in fields.items():
            if isinstance(value, datetime):
                values.append(iso(value))
            else:
                values.append(value)
        values.append(iso(utcnow()))
        values.append(publication_id)
        self._connection.execute(
            f"UPDATE publications SET {assignments}, updated_at = ? "
            "WHERE publication_id = ?",
            values,
        )
        self._connection.commit()


def _row_to_publication(row: sqlite3.Row) -> Publication:
    return Publication(
        publication_id=row["publication_id"],
        channel_id=row["channel_id"],
        project_id=row["project_id"],
        render_id=row["render_id"],
        status=row["status"],
        approved_by=row["approved_by"],
        approved_at=(
            datetime.fromisoformat(row["approved_at"]) if row["approved_at"] else None
        ),
        scheduled_for=(
            datetime.fromisoformat(row["scheduled_for"])
            if row["scheduled_for"]
            else None
        ),
        published_at=(
            datetime.fromisoformat(row["published_at"])
            if row["published_at"]
            else None
        ),
        youtube_video_id=row["youtube_video_id"],
        payload=json.loads(row["payload"]),
        error=row["error"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )
