"""Channel registry, workspaces and channel-scoped configuration.

A channel owns its identity, branding, settings, memory, research,
assets, scripts, projects, publishing history and analytics. All of it
is addressed through a :class:`ChannelScope` so an ordinary query can
never reach another channel's private rows.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from shadow_platform.audit import PlatformAudit
from shadow_platform.db import iso, utcnow
from shadow_platform.errors import (
    ChannelError,
    ChannelNotFound,
    ChannelNotOperational,
)
from shadow_platform.scoping import ChannelScope, require_channel

SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")

VALID_STATUSES = {"ACTIVE", "SUSPENDED", "ARCHIVED"}

DEFAULT_POLICIES: dict[str, dict[str, Any]] = {
    "documentary": {
        "factual_standard": "evidence-first",
        "allegation_labeling": True,
        "victim_protection": True,
        "require_source_for_claims": True,
        "disallowed": [
            "presenting allegations as established fact",
            "publishing private personal information",
            "actionable criminal instructions",
        ],
    },
    "football": {
        "factual_standard": "sourced-and-dated",
        "separate_confirmed_from_speculation": True,
        "date_time_sensitive_information": True,
        "footage_licensing_required": True,
        "disallowed": [
            "fabricated quotations",
            "fabricated transfer claims",
            "unlicensed broadcast footage",
        ],
    },
    "general": {
        "factual_standard": "sourced",
        "require_source_for_claims": True,
    },
}

DEFAULT_SETTINGS: dict[str, dict[str, str]] = {
    "documentary": {
        "video_format": "documentary-long",
        "target_duration_seconds": "1080",
        "voice_profile": "documentary-narrator",
        "publishing_mode": "human-approval",
    },
    "football": {
        "video_format": "analysis-long",
        "target_duration_seconds": "720",
        "voice_profile": "football-analyst",
        "publishing_mode": "human-approval",
    },
    "general": {
        "video_format": "explainer",
        "target_duration_seconds": "480",
        "voice_profile": "neutral-narrator",
        "publishing_mode": "human-approval",
    },
}


@dataclass(frozen=True)
class Branding:
    channel_id: str
    primary_color: str = "#101218"
    secondary_color: str = "#c8a24a"
    font_family: str = "DejaVu Sans"
    tone: str = "measured"
    logo_path: str | None = None
    guidelines: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Channel:
    channel_id: str
    slug: str
    name: str
    niche: str
    status: str
    description: str
    audience: str
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None


@dataclass(frozen=True)
class ChannelWorkspace:
    channel: Channel
    root: Path
    research: Path
    assets: Path
    scripts: Path
    renders: Path
    thumbnails: Path
    audio: Path

    def as_dict(self) -> dict[str, str]:
        return {
            "root": str(self.root),
            "research": str(self.research),
            "assets": str(self.assets),
            "scripts": str(self.scripts),
            "renders": str(self.renders),
            "thumbnails": str(self.thumbnails),
            "audio": str(self.audio),
        }


def _row_to_channel(row: sqlite3.Row) -> Channel:
    return Channel(
        channel_id=row["channel_id"],
        slug=row["slug"],
        name=row["name"],
        niche=row["niche"],
        status=row["status"],
        description=row["description"],
        audience=row["audience"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        archived_at=(
            datetime.fromisoformat(row["archived_at"])
            if row["archived_at"]
            else None
        ),
    )


class ChannelService:
    """Create, configure, suspend, archive and restore channels."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        storage_root: Path,
        *,
        actor: str = "system",
    ) -> None:
        self._connection = connection
        self._storage_root = Path(storage_root)
        self._actor = actor
        self.audit = PlatformAudit(connection)

    # -- creation -----------------------------------------------------

    def create_channel(
        self,
        *,
        slug: str,
        name: str,
        niche: str = "general",
        description: str = "",
        audience: str = "",
        branding: Branding | None = None,
        settings: dict[str, str] | None = None,
        channel_id: str | None = None,
    ) -> Channel:
        slug = slug.strip().lower()
        if not SLUG_PATTERN.match(slug):
            raise ChannelError(
                "Channel slug must be lowercase letters, numbers and hyphens "
                "(2-64 characters)."
            )
        if not name.strip():
            raise ChannelError("Channel name is required.")

        existing = self._connection.execute(
            "SELECT channel_id FROM channels WHERE slug = ?", (slug,)
        ).fetchone()
        if existing is not None:
            raise ChannelError(f"Channel slug '{slug}' already exists.")

        now = utcnow()
        identifier = channel_id or str(uuid4())

        with self._connection:
            self._connection.execute(
                """
                INSERT INTO channels (
                    channel_id, slug, name, niche, status, description,
                    audience, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (
                    identifier,
                    slug,
                    name.strip(),
                    niche,
                    description.strip(),
                    audience.strip(),
                    iso(now),
                    iso(now),
                ),
            )

        merged_settings = dict(DEFAULT_SETTINGS.get(niche, DEFAULT_SETTINGS["general"]))
        merged_settings["editorial_policy"] = json.dumps(
            DEFAULT_POLICIES.get(niche, DEFAULT_POLICIES["general"]),
            sort_keys=True,
        )
        merged_settings.update(settings or {})
        for key, value in merged_settings.items():
            self.set_setting(identifier, key, value)

        self.set_branding(
            identifier,
            branding
            or Branding(
                channel_id=identifier,
                tone="measured" if niche == "documentary" else "energetic",
            ),
        )

        self.workspace(identifier)
        self.audit.record(
            actor=self._actor,
            action="channel.create",
            target=identifier,
            channel_id=identifier,
            detail={"slug": slug, "niche": niche},
        )
        return self.get(identifier)

    # -- reads --------------------------------------------------------

    def get(self, channel_id: str) -> Channel:
        return _row_to_channel(require_channel(self._connection, channel_id))

    def get_by_slug(self, slug: str) -> Channel:
        row = self._connection.execute(
            "SELECT * FROM channels WHERE slug = ?", (slug,)
        ).fetchone()
        if row is None:
            raise ChannelNotFound(f"Channel slug '{slug}' does not exist.")
        return _row_to_channel(row)

    def find_by_slug(self, slug: str) -> Channel | None:
        try:
            return self.get_by_slug(slug)
        except ChannelNotFound:
            return None

    def list_channels(self, status: str | None = None) -> list[Channel]:
        if status is None:
            rows = self._connection.execute(
                "SELECT * FROM channels ORDER BY created_at ASC"
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM channels WHERE status = ? ORDER BY created_at ASC",
                (status,),
            ).fetchall()
        return [_row_to_channel(row) for row in rows]

    def scope(self, channel_id: str, *, operational: bool = True) -> ChannelScope:
        require_channel(self._connection, channel_id, operational=operational)
        return ChannelScope(channel_id)

    def scoped_connection(self, scope: ChannelScope) -> sqlite3.Connection:
        """Return the connection after confirming the scope is valid."""

        require_channel(self._connection, scope.channel_id)
        return self._connection

    # -- profile ------------------------------------------------------

    def update_profile(
        self,
        channel_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        audience: str | None = None,
        niche: str | None = None,
    ) -> Channel:
        channel = self.get(channel_id)
        self._connection.execute(
            """
            UPDATE channels SET name = ?, description = ?, audience = ?,
                niche = ?, updated_at = ?
            WHERE channel_id = ?
            """,
            (
                name.strip() if name else channel.name,
                description.strip() if description is not None else channel.description,
                audience.strip() if audience is not None else channel.audience,
                niche or channel.niche,
                iso(utcnow()),
                channel_id,
            ),
        )
        self._connection.commit()
        self.audit.record(
            actor=self._actor,
            action="channel.update",
            target=channel_id,
            channel_id=channel_id,
        )
        return self.get(channel_id)

    def _set_status(self, channel_id: str, status: str) -> Channel:
        if status not in VALID_STATUSES:
            raise ChannelError(f"Unknown channel status: {status}")
        self.get(channel_id)
        archived_at = iso(utcnow()) if status == "ARCHIVED" else None
        self._connection.execute(
            "UPDATE channels SET status = ?, archived_at = ?, updated_at = ? "
            "WHERE channel_id = ?",
            (status, archived_at, iso(utcnow()), channel_id),
        )
        self._connection.commit()
        return self.get(channel_id)

    def suspend(self, channel_id: str) -> Channel:
        channel = self._set_status(channel_id, "SUSPENDED")
        self.audit.record(
            actor=self._actor, action="channel.suspend", target=channel_id,
            channel_id=channel_id,
        )
        return channel

    def resume(self, channel_id: str) -> Channel:
        channel = self._set_status(channel_id, "ACTIVE")
        self.audit.record(
            actor=self._actor, action="channel.resume", target=channel_id,
            channel_id=channel_id,
        )
        return channel

    def archive(self, channel_id: str) -> Channel:
        channel = self._set_status(channel_id, "ARCHIVED")
        self.audit.record(
            actor=self._actor, action="channel.archive", target=channel_id,
            channel_id=channel_id,
        )
        return channel

    def restore(self, channel_id: str) -> Channel:
        channel = self.get(channel_id)
        if channel.status != "ARCHIVED":
            raise ChannelError("Only archived channels can be restored.")
        return self.resume(channel_id)

    # -- settings -----------------------------------------------------

    def set_setting(self, channel_id: str, key: str, value: str) -> None:
        self.get(channel_id)
        self._connection.execute(
            """
            INSERT INTO channel_settings (channel_id, key, value, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_id, key) DO UPDATE SET
                value = excluded.value, updated_at = excluded.updated_at
            """,
            (channel_id, key, str(value), iso(utcnow())),
        )
        self._connection.commit()

    def get_setting(self, channel_id: str, key: str, default: str | None = None) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM channel_settings WHERE channel_id = ? AND key = ?",
            (channel_id, key),
        ).fetchone()
        return row["value"] if row else default

    def settings(self, channel_id: str) -> dict[str, str]:
        rows = self._connection.execute(
            "SELECT key, value FROM channel_settings WHERE channel_id = ? "
            "ORDER BY key",
            (channel_id,),
        ).fetchall()
        return {row["key"]: row["value"] for row in rows}

    def editorial_policy(self, channel_id: str) -> dict[str, Any]:
        raw = self.get_setting(channel_id, "editorial_policy")
        return json.loads(raw) if raw else dict(DEFAULT_POLICIES["general"])

    # -- branding -----------------------------------------------------

    def set_branding(self, channel_id: str, branding: Branding) -> Branding:
        self.get(channel_id)
        self._connection.execute(
            """
            INSERT INTO channel_branding (
                channel_id, primary_color, secondary_color, font_family,
                tone, logo_path, guidelines, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                primary_color = excluded.primary_color,
                secondary_color = excluded.secondary_color,
                font_family = excluded.font_family,
                tone = excluded.tone,
                logo_path = excluded.logo_path,
                guidelines = excluded.guidelines,
                updated_at = excluded.updated_at
            """,
            (
                channel_id,
                branding.primary_color,
                branding.secondary_color,
                branding.font_family,
                branding.tone,
                branding.logo_path,
                json.dumps(branding.guidelines, sort_keys=True),
                iso(utcnow()),
            ),
        )
        self._connection.commit()
        return self.get_branding(channel_id)

    def get_branding(self, channel_id: str) -> Branding:
        self.get(channel_id)
        row = self._connection.execute(
            "SELECT * FROM channel_branding WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        if row is None:
            return Branding(channel_id=channel_id)
        return Branding(
            channel_id=row["channel_id"],
            primary_color=row["primary_color"],
            secondary_color=row["secondary_color"],
            font_family=row["font_family"],
            tone=row["tone"],
            logo_path=row["logo_path"],
            guidelines=json.loads(row["guidelines"]),
        )

    # -- memory -------------------------------------------------------

    def remember(
        self,
        channel_id: str,
        kind: str,
        content: str,
        source_ref: str | None = None,
    ) -> str:
        self.get(channel_id)
        memory_id = str(uuid4())
        self._connection.execute(
            """
            INSERT INTO channel_memory (
                memory_id, channel_id, kind, content, source_ref, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (memory_id, channel_id, kind, content, source_ref, iso(utcnow())),
        )
        self._connection.commit()
        return memory_id

    def memories(self, channel_id: str, kind: str | None = None) -> list[dict[str, Any]]:
        if kind is None:
            rows = self._connection.execute(
                "SELECT * FROM channel_memory WHERE channel_id = ? "
                "ORDER BY created_at DESC",
                (channel_id,),
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM channel_memory WHERE channel_id = ? AND kind = ? "
                "ORDER BY created_at DESC",
                (channel_id, kind),
            ).fetchall()
        return [
            {
                "memory_id": row["memory_id"],
                "kind": row["kind"],
                "content": row["content"],
                "source_ref": row["source_ref"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def forget(self, channel_id: str, memory_id: str | None = None) -> int:
        """Delete one memory record, or all of a channel's memory."""

        if memory_id is None:
            cursor = self._connection.execute(
                "DELETE FROM channel_memory WHERE channel_id = ?", (channel_id,)
            )
        else:
            cursor = self._connection.execute(
                "DELETE FROM channel_memory WHERE channel_id = ? AND memory_id = ?",
                (channel_id, memory_id),
            )
        self._connection.commit()
        self.audit.record(
            actor=self._actor,
            action="channel.memory.delete",
            target=memory_id or channel_id,
            channel_id=channel_id,
            detail={"deleted": cursor.rowcount},
        )
        return cursor.rowcount

    # -- workspace ----------------------------------------------------

    def workspace(self, channel_id: str) -> ChannelWorkspace:
        channel = self.get(channel_id)
        root = self._storage_root / channel.slug
        paths = {
            "research": root / "research",
            "assets": root / "assets",
            "scripts": root / "scripts",
            "renders": root / "renders",
            "thumbnails": root / "thumbnails",
            "audio": root / "audio",
        }
        for path in paths.values():
            path.mkdir(parents=True, exist_ok=True)
        return ChannelWorkspace(channel=channel, root=root, **paths)

    # -- initial profiles ---------------------------------------------

    def seed_initial_channels(self) -> list[Channel]:
        """Create the two initial channel profiles exactly once."""

        seeds = [
            dict(
                slug="shadow-files",
                name="Shadow Files",
                niche="documentary",
                description=(
                    "True crime, historical investigations, unsolved cases and "
                    "evidence-based documentaries."
                ),
                audience=(
                    "Viewers interested in factual investigative storytelling."
                ),
                branding=Branding(
                    channel_id="",
                    primary_color="#0d0f14",
                    secondary_color="#c8a24a",
                    font_family="DejaVu Sans",
                    tone="measured, grave, precise",
                ),
            ),
            dict(
                slug="football",
                name="Shadow Files Football",
                niche="football",
                description=(
                    "Football news, tactical analysis, match previews, club "
                    "history, transfers and football storytelling."
                ),
                audience="Football supporters who want tactical and historical depth.",
                branding=Branding(
                    channel_id="",
                    primary_color="#0b1f14",
                    secondary_color="#38d996",
                    font_family="DejaVu Sans",
                    tone="energetic, analytical, sourced",
                ),
            ),
        ]

        created: list[Channel] = []
        for seed in seeds:
            if self.find_by_slug(seed["slug"]) is not None:
                continue
            created.append(self.create_channel(**seed))
        return created

    # -- dashboard summary --------------------------------------------

    def overview(self, channel_id: str) -> dict[str, Any]:
        channel = self.get(channel_id)
        counts: dict[str, int] = {}
        for table in (
            "research_documents",
            "research_claims",
            "content_projects",
            "scripts",
            "assets",
            "renders",
            "publications",
            "platform_jobs",
        ):
            row = self._connection.execute(
                f"SELECT COUNT(*) AS total FROM {table} WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            counts[table] = int(row["total"])

        queued = self._connection.execute(
            "SELECT COUNT(*) AS total FROM platform_jobs WHERE channel_id = ? "
            "AND status IN ('QUEUED', 'RUNNING')",
            (channel_id,),
        ).fetchone()

        return {
            "channel": {
                "channel_id": channel.channel_id,
                "slug": channel.slug,
                "name": channel.name,
                "niche": channel.niche,
                "status": channel.status,
                "description": channel.description,
                "audience": channel.audience,
            },
            "branding": {
                "primary_color": self.get_branding(channel_id).primary_color,
                "secondary_color": self.get_branding(channel_id).secondary_color,
                "font_family": self.get_branding(channel_id).font_family,
                "tone": self.get_branding(channel_id).tone,
            },
            "counts": counts,
            "active_jobs": int(queued["total"]),
            "workspace": self.workspace(channel_id).as_dict(),
        }
