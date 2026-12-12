"""Durable, version-controlled research ingestion.

The production runner starts on a fresh GitHub Actions machine for every
request, so its SQLite research library is empty unless something puts
approved sources back into it. The Actions cache helps, but a cache can be
evicted, and a cache is not a source of truth.

Approved sources therefore live in the repository:

    research/sources/<channel-slug>/<source>.md

Each file carries a small front-matter block with its provenance (title,
canonical URI, publisher, publication date, retrieval date and licence) and a
body of factual, attributed sentences. At the start of every production run
the runner ingests the sources for the resolved channel only, so:

- research survives separate Actions runs without depending on a cache;
- every claim is traceable to a document, a publisher and a URI;
- ingestion is idempotent (the document checksum and the claim statement are
  unique per channel), so a repeated run never duplicates research;
- a channel with no approved sources fails closed instead of inventing facts.

Nothing here fetches the web, rewrites a source or promotes an unverified
statement to a fact. The claim classifier in :mod:`shadow_platform.research`
decides the claim type from the sentence itself, so an allegation stays an
allegation.

Reviewed editorial corrections live in ``research/reviews/<channel>/claims.json``
and are applied after extraction by :mod:`shadow_platform.editorial_overrides`.
They are version-controlled, so a correction is rebuilt from Git when the
runner database is lost.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shadow_platform.editorial_overrides import (
    OverrideReport,
    apply_overrides,
    reviews_root_for,
)
from shadow_platform.errors import PlatformError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from shadow_platform.orchestrator import PlatformServices
    from shadow_platform.scoping import ChannelScope

SOURCES_ROOT = Path("research/sources")
REQUIRED_FIELDS = ("title", "uri", "publisher", "retrieved_at", "licence")
MIN_BODY_CHARS = 200

# Sentinel: derive the review directory from the sources root.
_DERIVE_REVIEWS = object()


class ResearchIngestionError(PlatformError):
    """Raised when approved research cannot be ingested safely."""


@dataclass(frozen=True)
class ApprovedSource:
    """One approved, provenance-carrying research document."""

    slug: str
    channel_slug: str
    title: str
    uri: str
    publisher: str
    retrieved_at: date
    licence: str
    body: str
    published_at: date | None = None
    path: Path | None = None

    def meta(self) -> dict[str, Any]:
        return {
            "licence": self.licence,
            "source_slug": self.slug,
            "channel_slug": self.channel_slug,
            "retrieved_at": self.retrieved_at.isoformat(),
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "approved": True,
        }


@dataclass
class IngestionReport:
    """What one channel's ingestion did, for logs and callbacks."""

    channel: str
    documents_created: int = 0
    documents_existing: int = 0
    claims_created: int = 0
    documents_superseded: int = 0
    superseded_sources: list[str] = field(default_factory=list)
    overrides_applied: int = 0
    overrides_unchanged: int = 0
    overrides_stale: int = 0
    overrides_revoked: int = 0
    overrides_needs_review: int = 0
    overrides: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "documents_created": self.documents_created,
            "documents_existing": self.documents_existing,
            "claims_created": self.claims_created,
            "documents_superseded": self.documents_superseded,
            "superseded_sources": self.superseded_sources,
            "overrides_applied": self.overrides_applied,
            "overrides_unchanged": self.overrides_unchanged,
            "overrides_stale": self.overrides_stale,
            "overrides_revoked": self.overrides_revoked,
            "overrides_needs_review": self.overrides_needs_review,
            "overrides": self.overrides,
            "sources": self.sources,
        }


def _parse_date(value: str, *, field_name: str, path: Path) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ResearchIngestionError(
            f"{path}: '{field_name}' must be an ISO date (YYYY-MM-DD), got {value!r}"
        ) from exc


def parse_source_file(path: Path, channel_slug: str) -> ApprovedSource:
    """Parse and validate one approved source file."""

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ResearchIngestionError(f"{path}: cannot be read ({exc})") from exc

    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ResearchIngestionError(f"{path}: missing front matter block")
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        raise ResearchIngestionError(f"{path}: front matter block is not closed")

    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition(":")
        if not separator:
            raise ResearchIngestionError(f"{path}: malformed front matter line {line!r}")
        meta[key.strip().lower()] = value.strip()

    missing = [name for name in REQUIRED_FIELDS if not meta.get(name)]
    if missing:
        raise ResearchIngestionError(
            f"{path}: missing required front matter: {', '.join(missing)}"
        )

    uri = meta["uri"]
    if not uri.startswith(("https://", "http://")):
        raise ResearchIngestionError(f"{path}: 'uri' must be an http(s) URL")

    licence = meta["licence"]
    if licence.strip().upper() in {"", "UNKNOWN", "NONE"}:
        raise ResearchIngestionError(
            f"{path}: 'licence' must state the access or reuse terms"
        )

    body = "\n".join(lines[end + 1 :]).strip()
    if len(body) < MIN_BODY_CHARS:
        raise ResearchIngestionError(
            f"{path}: body is too short ({len(body)} characters); a source must "
            "carry real, attributed text"
        )

    published_at = (
        _parse_date(meta["published_at"], field_name="published_at", path=path)
        if meta.get("published_at")
        else None
    )
    retrieved_at = _parse_date(
        meta["retrieved_at"], field_name="retrieved_at", path=path
    )

    return ApprovedSource(
        slug=path.stem,
        channel_slug=channel_slug,
        title=meta["title"],
        uri=uri,
        publisher=meta["publisher"],
        retrieved_at=retrieved_at,
        licence=licence,
        body=body,
        published_at=published_at,
        path=path,
    )


def channel_source_dir(root: str | Path | None, channel_slug: str) -> Path:
    base = Path(root) if root is not None else SOURCES_ROOT
    return base / channel_slug


def load_sources(
    root: str | Path | None, channel_slug: str
) -> list[ApprovedSource]:
    """Load every approved source for one channel, in a stable order."""

    directory = channel_source_dir(root, channel_slug)
    if not directory.is_dir():
        raise ResearchIngestionError(
            f"no approved research directory for channel '{channel_slug}' "
            f"({directory}); add sources before producing"
        )
    files = sorted(directory.glob("*.md"))
    if not files:
        raise ResearchIngestionError(
            f"no approved research files for channel '{channel_slug}' in {directory}"
        )
    return [parse_source_file(path, channel_slug) for path in files]


def ingest_channel(
    services: "PlatformServices",
    scope: "ChannelScope",
    *,
    root: str | Path | None = None,
    reviews_root: str | Path | None | object = _DERIVE_REVIEWS,
    actor: str = "research-ingestion",
) -> IngestionReport:
    """Ingest the approved sources of one channel into its research library.

    Idempotent: an unchanged source is stored once and its claims are not
    extracted twice.
    """

    channel = services.channels.get(scope.channel_id)
    if channel.status != "ACTIVE":
        raise ResearchIngestionError(
            f"channel '{channel.slug}' is {channel.status.lower()}, not active"
        )

    sources = load_sources(root, channel.slug)
    report = IngestionReport(channel=channel.slug)
    active_document_ids: set[str] = set()

    for source in sources:
        document, created = services.research.add_text(
            scope,
            title=source.title,
            text=source.body,
            uri=source.uri,
            publisher=source.publisher,
            published_at=(
                datetime.combine(source.published_at, time.min, tzinfo=timezone.utc)
                if source.published_at
                else None
            ),
            kind="markdown",
            meta=source.meta(),
            retrieved_at=datetime.combine(
                source.retrieved_at, time.min, tzinfo=timezone.utc
            ),
        )
        active_document_ids.add(document.document_id)
        if document.meta.get("superseded_at"):
            # The source was withdrawn and has now returned: keep its identity
            # and provenance, and let its claims count again.
            services.research.reinstate_document(scope, document.document_id)
        claims = services.research.extract_claims(scope, document.document_id)
        if created:
            report.documents_created += 1
        else:
            report.documents_existing += 1
        report.claims_created += len(claims)
        report.sources.append(
            {
                "slug": source.slug,
                "title": source.title,
                "uri": source.uri,
                "publisher": source.publisher,
                "published_at": (
                    source.published_at.isoformat() if source.published_at else None
                ),
                "retrieved_at": source.retrieved_at.isoformat(),
                "licence": source.licence,
                "document_id": document.document_id,
                "checksum": document.checksum,
                "created": created,
                "claims": len(claims),
            }
        )

    # A source removed from the repository, or replaced by a changed body,
    # must stop feeding production. Nothing is deleted: the stale documents and
    # their claims are marked superseded/OUTDATED and stay auditable.
    retired = services.research.retire_derived_documents(scope, active_document_ids)
    report.documents_superseded = len(retired)
    report.superseded_sources = [
        str(document.meta.get("source_slug") or document.title) for document in retired
    ]

    # Version-controlled editorial corrections are applied after extraction (and
    # after supersession), so a lost runner database rebuilds the same reviewed
    # classifications from Git. A stale correction is reported, never applied to
    # a different claim.
    review_location = (
        reviews_root_for(root) if reviews_root is _DERIVE_REVIEWS else reviews_root
    )
    overrides: OverrideReport = apply_overrides(
        services,
        scope,
        reviews_root=review_location,  # type: ignore[arg-type]
        actor=actor,
    )
    report.overrides_applied = overrides.applied
    report.overrides_unchanged = overrides.unchanged
    report.overrides_stale = overrides.stale
    report.overrides_revoked = overrides.revoked
    report.overrides_needs_review = overrides.needs_review
    report.overrides = [outcome.as_dict() for outcome in overrides.outcomes]

    services.audit.record(
        actor=actor,
        action="research.ingest_approved",
        target=channel.channel_id,
        channel_id=channel.channel_id,
        detail={
            "documents_created": report.documents_created,
            "documents_existing": report.documents_existing,
            "claims_created": report.claims_created,
            "documents_superseded": report.documents_superseded,
            "superseded_sources": report.superseded_sources,
            "overrides_applied": report.overrides_applied,
            "overrides_unchanged": report.overrides_unchanged,
            "overrides_stale": report.overrides_stale,
            "overrides_revoked": report.overrides_revoked,
            "overrides_needs_review": report.overrides_needs_review,
            "stale_overrides": [
                outcome["override_id"]
                for outcome in report.overrides
                if outcome["status"] == "stale"
            ],
            "revoked_overrides": [
                outcome["override_id"]
                for outcome in report.overrides
                if outcome["status"] == "revoked"
            ],
            "needs_review_overrides": [
                outcome["override_id"]
                for outcome in report.overrides
                if outcome["status"] == "needs_review"
            ],
            "sources": [source["slug"] for source in report.sources],
        },
    )
    return report


def ingest_all(
    services: "PlatformServices",
    *,
    root: str | Path | None = None,
    reviews_root: str | Path | None | object = _DERIVE_REVIEWS,
    actor: str = "research-ingestion",
) -> list[IngestionReport]:
    """Ingest approved sources for every active channel that has a directory."""

    base = Path(root) if root is not None else SOURCES_ROOT
    reports: list[IngestionReport] = []
    for channel in services.channels.list_channels(status="ACTIVE"):
        if not (base / channel.slug).is_dir():
            continue
        reports.append(
            ingest_channel(
                services,
                services.channels.scope(channel.channel_id),
                root=root,
                reviews_root=reviews_root,
                actor=actor,
            )
        )
    return reports


def report_json(report: IngestionReport) -> str:
    return json.dumps(report.as_dict(), sort_keys=True)
