"""Durable, version-controlled editorial overrides for research claims.

The claim classifier is deterministic, but an editor sometimes must correct
its result (an opinion marker inside reported speech, an attribution that
sits in the previous sentence). A correction typed into a runner's SQLite
database is lost when that runner is discarded.

Reviewed corrections therefore live in the repository:

    research/reviews/<channel-slug>/claims.json

Each record names the source by its stable slug and a content checksum, and
the claim by a digest of its statement. It never names a database id, because
``document_id`` and ``claim_id`` are random and differ on every fresh
database. Ingestion re-derives the same documents and claims from the
approved sources, then applies the review file, so the decision is restored
exactly and only to the claim it was written for.

Safety rules enforced here:

- the current review file is authoritative: a correction that it no longer
  lists is revoked, and the claim goes back to its extracted classification;
- a review file belongs to one channel and can never touch another channel;
- a record must match its source content checksum and its statement digest,
  otherwise it is reported as stale and is *not* applied;
- a stale record is kept in Git, never deleted;
- a ``VERIFIED`` override needs supporting evidence and an explicit approval
  record, so an unsupported claim is never promoted silently;
- the classifier's own result stays in the claim row for audit.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shadow_platform.errors import PlatformError
from shadow_platform.research import CLAIM_TYPES, VERIFIED

if TYPE_CHECKING:  # pragma: no cover - typing only
    from shadow_platform.orchestrator import PlatformServices
    from shadow_platform.scoping import ChannelScope

REVIEWS_ROOT = Path("research/reviews")
SCHEMA_VERSION = 1
MIN_RATIONALE_CHARS = 20

APPLIED = "applied"
UNCHANGED = "unchanged"
STALE = "stale"
REVOKED = "revoked"
NEEDS_REVIEW = "needs_review"
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,80}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class EditorialOverrideError(PlatformError):
    """Raised when a review file is malformed or unsafe to apply."""


def normalise_statement(statement: str) -> str:
    """Collapse whitespace so a statement digest is stable."""

    return re.sub(r"\s+", " ", statement).strip()


def statement_digest(statement: str) -> str:
    return hashlib.sha256(normalise_statement(statement).encode("utf-8")).hexdigest()


def content_digest(text: str) -> str:
    """Digest of a source body, independent of any database or channel id."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def reviews_path(root: str | Path | None, channel_slug: str) -> Path:
    base = Path(root) if root is not None else REVIEWS_ROOT
    return base / channel_slug / "claims.json"


def reviews_root_for(sources_root: str | Path | None) -> Path | None:
    """Where review files sit relative to a custom sources root.

    ``research/sources`` and ``research/reviews`` are siblings. A caller that
    supplies its own sources directory gets the sibling ``reviews`` directory
    when it exists, so a test fixture never reads the repository reviews.
    """

    if sources_root is None:
        return REVIEWS_ROOT
    candidate = Path(sources_root).parent / "reviews"
    return candidate if candidate.is_dir() else None


@dataclass(frozen=True)
class EditorialOverride:
    override_id: str
    document_slug: str
    source_sha256: str
    claim_sha256: str
    claim_type: str
    rationale: str
    reviewer: str
    reviewed_at: date
    source_uri: str = ""
    statement_excerpt: str = ""
    previous_claim_type: str | None = None
    supporting_evidence: tuple[str, ...] = ()
    approval: dict[str, str] | None = None


@dataclass(frozen=True)
class OverrideOutcome:
    override_id: str
    status: str  # "applied", "unchanged", "stale", "revoked" or "needs_review"
    claim_type: str
    claim_id: str | None = None
    document_id: str | None = None
    previous_claim_type: str | None = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "override_id": self.override_id,
            "status": self.status,
            "claim_type": self.claim_type,
            "claim_id": self.claim_id,
            "document_id": self.document_id,
            "previous_claim_type": self.previous_claim_type,
            "reason": self.reason,
        }


@dataclass
class OverrideReport:
    channel: str
    outcomes: list[OverrideOutcome] = field(default_factory=list)

    @property
    def applied(self) -> int:
        return sum(1 for o in self.outcomes if o.status == APPLIED)

    @property
    def unchanged(self) -> int:
        return sum(1 for o in self.outcomes if o.status == UNCHANGED)

    @property
    def stale(self) -> int:
        return sum(1 for o in self.outcomes if o.status == STALE)

    @property
    def revoked(self) -> int:
        return sum(1 for o in self.outcomes if o.status == REVOKED)

    @property
    def needs_review(self) -> int:
        return sum(1 for o in self.outcomes if o.status == NEEDS_REVIEW)

    @property
    def stale_overrides(self) -> list[dict[str, Any]]:
        return [o.as_dict() for o in self.outcomes if o.status == STALE]

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "applied": self.applied,
            "unchanged": self.unchanged,
            "stale": self.stale,
            "revoked": self.revoked,
            "needs_review": self.needs_review,
            "overrides": [o.as_dict() for o in self.outcomes],
        }


def _text(entry: dict[str, Any], name: str, *, where: str, minimum: int = 1) -> str:
    value = entry.get(name)
    if not isinstance(value, str) or len(value.strip()) < minimum:
        raise EditorialOverrideError(
            f"{where}: '{name}' is required and must be at least {minimum} "
            "characters"
        )
    return value.strip()


def _sha256(entry: dict[str, Any], name: str, *, where: str) -> str:
    value = _text(entry, name, where=where)
    if not SHA256_PATTERN.match(value):
        raise EditorialOverrideError(
            f"{where}: '{name}' must be a lowercase SHA-256 hex digest"
        )
    return value


def _iso_date(value: str, *, where: str, name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise EditorialOverrideError(
            f"{where}: '{name}' must be an ISO date (YYYY-MM-DD), got {value!r}"
        ) from exc


def _parse_override(entry: Any, *, path: Path, index: int) -> EditorialOverride:
    where = f"{path}: overrides[{index}]"
    if not isinstance(entry, dict):
        raise EditorialOverrideError(f"{where}: each override must be an object")

    override_id = _text(entry, "override_id", where=where)
    document_slug = _text(entry, "document_slug", where=where)
    for label, value in (("override_id", override_id), ("document_slug", document_slug)):
        if not SLUG_PATTERN.match(value):
            raise EditorialOverrideError(
                f"{where}: '{label}' must be lowercase letters, numbers and "
                "hyphens"
            )

    claim_type = _text(entry, "claim_type", where=where).upper()
    if claim_type not in CLAIM_TYPES:
        raise EditorialOverrideError(
            f"{where}: unknown claim type {claim_type!r}; expected one of "
            f"{', '.join(CLAIM_TYPES)}"
        )

    previous = entry.get("previous_claim_type")
    if previous is not None:
        if not isinstance(previous, str) or previous.strip().upper() not in CLAIM_TYPES:
            raise EditorialOverrideError(
                f"{where}: 'previous_claim_type' must be a known claim type"
            )
        previous = previous.strip().upper()

    source_uri = entry.get("source_uri", "")
    if source_uri and (
        not isinstance(source_uri, str)
        or not source_uri.strip().startswith(("https://", "http://"))
    ):
        raise EditorialOverrideError(
            f"{where}: 'source_uri' must be an http(s) URL when present"
        )

    excerpt = entry.get("statement_excerpt", "")
    if excerpt and not isinstance(excerpt, str):
        raise EditorialOverrideError(
            f"{where}: 'statement_excerpt' must be a string when present"
        )

    evidence = entry.get("supporting_evidence", [])
    if not isinstance(evidence, list) or any(
        not isinstance(item, str)
        or not item.strip().startswith(("https://", "http://"))
        for item in evidence
    ):
        raise EditorialOverrideError(
            f"{where}: 'supporting_evidence' must be a list of http(s) URLs"
        )

    approval = entry.get("approval")
    if approval is not None:
        if not isinstance(approval, dict):
            raise EditorialOverrideError(
                f"{where}: 'approval' must be an object"
            )
        approved_by = approval.get("approved_by")
        approved_at = approval.get("approved_at")
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise EditorialOverrideError(
                f"{where}: 'approval.approved_by' is required"
            )
        if not isinstance(approved_at, str) or not approved_at.strip():
            raise EditorialOverrideError(
                f"{where}: 'approval.approved_at' is required"
            )
        approval = {
            "approved_by": approved_by.strip(),
            "approved_at": _iso_date(
                approved_at.strip(), where=where, name="approval.approved_at"
            ).isoformat(),
        }

    if claim_type == VERIFIED:
        if not evidence:
            raise EditorialOverrideError(
                f"{where}: a VERIFIED override needs 'supporting_evidence'"
            )
        if approval is None:
            raise EditorialOverrideError(
                f"{where}: a VERIFIED override needs an explicit 'approval' "
                "record; an unsupported claim must not be promoted to VERIFIED"
            )

    reviewed_at = _iso_date(
        _text(entry, "reviewed_at", where=where), where=where, name="reviewed_at"
    )

    return EditorialOverride(
        override_id=override_id,
        document_slug=document_slug,
        source_sha256=_sha256(entry, "source_sha256", where=where),
        claim_sha256=_sha256(entry, "claim_sha256", where=where),
        claim_type=claim_type,
        rationale=_text(
            entry, "rationale", where=where, minimum=MIN_RATIONALE_CHARS
        ),
        reviewer=_text(entry, "reviewer", where=where),
        reviewed_at=reviewed_at,
        source_uri=source_uri.strip() if isinstance(source_uri, str) else "",
        statement_excerpt=excerpt.strip() if isinstance(excerpt, str) else "",
        previous_claim_type=previous,
        supporting_evidence=tuple(item.strip() for item in evidence),
        approval=approval,
    )


def load_overrides(
    root: str | Path | None, channel_slug: str
) -> list[EditorialOverride]:
    """Load and validate one channel's review file.

    A missing file means "no corrections"; a malformed file raises, because a
    review that cannot be trusted must stop the run instead of being ignored.
    """

    path = reviews_path(root, channel_slug)
    if not path.is_file():
        return []

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EditorialOverrideError(
            f"{path}: cannot be read as JSON ({exc})"
        ) from exc

    if not isinstance(payload, dict):
        raise EditorialOverrideError(f"{path}: the review file must be an object")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise EditorialOverrideError(
            f"{path}: 'schema_version' must be {SCHEMA_VERSION}"
        )
    file_channel = payload.get("channel")
    if file_channel != channel_slug:
        raise EditorialOverrideError(
            f"{path}: 'channel' is {file_channel!r} but the review file sits in "
            f"the '{channel_slug}' directory; an override cannot cross channels"
        )
    entries = payload.get("overrides")
    if not isinstance(entries, list):
        raise EditorialOverrideError(f"{path}: 'overrides' must be a list")

    overrides: list[EditorialOverride] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        override = _parse_override(entry, path=path, index=index)
        if override.override_id in seen:
            raise EditorialOverrideError(
                f"{path}: duplicate override_id {override.override_id!r}"
            )
        seen.add(override.override_id)
        overrides.append(override)
    return overrides


def _revocation_blocker(document: Any, claim: Any) -> str | None:
    """Say why the extracted classification cannot be restored, if it cannot.

    ``None`` means restoration is safe: the claim still points at its own
    active, approved source document and keeps its own extracted type.
    """

    if document is None:
        return (
            "the source document no longer exists in this channel; refusing "
            "to restore a classification without its provenance"
        )
    if document.meta.get("superseded_at"):
        return (
            "the source document is withdrawn or superseded; the claim stays "
            "OUTDATED and the override stays attached until the source returns"
        )
    if not document.meta.get("approved"):
        return (
            "the source document is not an approved repository source; "
            "refusing to guess"
        )
    if not claim.original_claim_type or claim.original_claim_type not in CLAIM_TYPES:
        return "the claim has no recorded extracted classification to restore"
    return None


def _revoke_absent_overrides(
    services: "PlatformServices",
    scope: "ChannelScope",
    *,
    channel_slug: str,
    approved_ids: set[str],
    report: OverrideReport,
    actor: str,
) -> None:
    """Undo applied corrections that the current review file no longer lists.

    A runner database can hold a correction that Git has since removed. The
    review file wins: the claim returns to the classification the classifier
    produced, but only when the claim still points at its own active, approved
    source document. A claim whose document is withdrawn or missing is marked
    for review instead, because a guess could show a stale correction as fact.

    Nothing is deleted. ``original_claim_type`` stays on the claim and the
    whole revocation goes to the audit log.
    """

    for claim in services.research.claims_with_editorial_override(scope):
        override_id = claim.override_id or ""
        if not override_id or override_id in approved_ids:
            continue

        document = services.research.get_document(scope, claim.document_id)
        blocker = _revocation_blocker(document, claim)
        if blocker is not None:
            report.outcomes.append(
                OverrideOutcome(
                    override_id=override_id,
                    status=NEEDS_REVIEW,
                    claim_type=claim.claim_type,
                    claim_id=claim.claim_id,
                    document_id=claim.document_id,
                    previous_claim_type=claim.original_claim_type,
                    reason=blocker,
                )
            )
            services.audit.record(
                actor=actor,
                action="research.editorial_override_needs_review",
                target=claim.claim_id,
                result="REVIEW",
                channel_id=scope.channel_id,
                detail={
                    "override_id": override_id,
                    "document_id": claim.document_id,
                    "document_slug": (
                        document.meta.get("source_slug") if document else None
                    ),
                    "channel": channel_slug,
                    "current_claim_type": claim.claim_type,
                    "original_claim_type": claim.original_claim_type,
                    "reason": blocker,
                    "review_file": str(reviews_path(None, channel_slug)),
                    "reviewed_by": actor,
                },
            )
            continue

        reason = f"override is no longer listed in the {channel_slug} review file"
        restored, _ = services.research.revoke_editorial_override(
            scope,
            claim.claim_id,
            override_id=override_id,
            reason=reason,
        )
        report.outcomes.append(
            OverrideOutcome(
                override_id=override_id,
                status=REVOKED,
                claim_type=restored.claim_type,
                claim_id=restored.claim_id,
                document_id=restored.document_id,
                previous_claim_type=claim.claim_type,
                reason=reason,
            )
        )
        services.audit.record(
            actor=actor,
            action="research.editorial_override_revoked",
            target=restored.claim_id,
            channel_id=scope.channel_id,
            detail={
                "override_id": override_id,
                "document_id": restored.document_id,
                "document_slug": (
                    document.meta.get("source_slug") if document else None
                ),
                "channel": channel_slug,
                "revoked_claim_type": claim.claim_type,
                "restored_claim_type": restored.claim_type,
                "original_claim_type": claim.original_claim_type,
                "reason": "the override id is absent from the current review file",
                "review_file": str(reviews_path(None, channel_slug)),
                "revoked_by": actor,
            },
        )


def apply_overrides(
    services: "PlatformServices",
    scope: "ChannelScope",
    *,
    reviews_root: str | Path | None = None,
    actor: str = "editorial-overrides",
) -> OverrideReport:
    """Reconcile and apply this channel's reviewed corrections.

    The current review file is authoritative. First any correction that an
    earlier run applied and the file no longer lists is revoked and its claim
    goes back to the extracted classification. Then the listed corrections are
    applied. Deterministic and idempotent: an already-applied correction
    reports ``unchanged``; a revoked one only reports ``revoked`` once.

    A record whose document, source checksum or statement no longer matches is
    reported ``stale``, is not applied, and stays in Git. A malformed review
    file raises before anything is changed.
    """

    channel = services.channels.get(scope.channel_id)
    overrides = load_overrides(reviews_root, channel.slug)
    report = OverrideReport(channel=channel.slug)
    approved_ids = {override.override_id for override in overrides}
    _revoke_absent_overrides(
        services,
        scope,
        channel_slug=channel.slug,
        approved_ids=approved_ids,
        report=report,
        actor=actor,
    )
    if not overrides:
        return report

    documents = services.research.list_documents(scope, limit=1000)
    approved: dict[str, list[Any]] = {}
    for document in documents:
        if not document.meta.get("approved"):
            continue
        slug = document.meta.get("source_slug")
        if not slug:
            continue
        approved.setdefault(str(slug), []).append(document)

    def stale(override: EditorialOverride, reason: str) -> None:
        outcome = OverrideOutcome(
            override_id=override.override_id,
            status="stale",
            claim_type=override.claim_type,
            previous_claim_type=override.previous_claim_type,
            reason=reason,
        )
        report.outcomes.append(outcome)
        services.audit.record(
            actor=actor,
            action="research.editorial_override_stale",
            target=override.override_id,
            result="SKIPPED",
            channel_id=scope.channel_id,
            detail={
                "reason": reason,
                "document_slug": override.document_slug,
                "source_sha256": override.source_sha256,
                "claim_sha256": override.claim_sha256,
                "reviewer": override.reviewer,
                "reviewed_at": override.reviewed_at.isoformat(),
            },
        )

    for override in overrides:
        candidates = [
            document
            for document in approved.get(override.document_slug, [])
            if not document.meta.get("superseded_at")
        ]
        if not candidates:
            stale(
                override,
                f"no active approved source document with slug "
                f"{override.document_slug!r} in channel {channel.slug!r}",
            )
            continue
        if len(candidates) > 1:
            stale(
                override,
                f"ambiguous source slug {override.document_slug!r}: "
                f"{len(candidates)} active documents match",
            )
            continue
        document = candidates[0]
        actual_source = content_digest(document.text)
        if actual_source != override.source_sha256:
            stale(
                override,
                "source content checksum does not match; the approved source "
                "changed, so this correction was not applied",
            )
            continue
        if override.source_uri and document.uri and override.source_uri != document.uri:
            stale(
                override,
                "source URI does not match the approved source document",
            )
            continue

        claims = services.research.claims(scope, document_id=document.document_id)
        matches = [
            claim
            for claim in claims
            if statement_digest(claim.statement) == override.claim_sha256
        ]
        if not matches:
            stale(
                override,
                "no claim in the source document matches the reviewed "
                "statement digest",
            )
            continue
        if len(matches) > 1:
            stale(
                override,
                f"the statement digest matches {len(matches)} claims; refusing "
                "to guess",
            )
            continue
        claim = matches[0]
        baseline = claim.original_claim_type or claim.claim_type
        if (
            override.previous_claim_type is not None
            and override.previous_claim_type != baseline
        ):
            stale(
                override,
                f"previous classification {override.previous_claim_type!r} does "
                f"not match the extracted classification {baseline!r}",
            )
            continue

        updated, changed = services.research.apply_editorial_override(
            scope,
            claim.claim_id,
            override.claim_type,
            override_id=override.override_id,
            rationale=override.rationale,
        )
        status = "applied" if changed else "unchanged"
        report.outcomes.append(
            OverrideOutcome(
                override_id=override.override_id,
                status=status,
                claim_type=updated.claim_type,
                claim_id=updated.claim_id,
                document_id=document.document_id,
                previous_claim_type=baseline,
            )
        )
        services.audit.record(
            actor=override.reviewer,
            action="research.editorial_override",
            target=updated.claim_id,
            channel_id=scope.channel_id,
            detail={
                "override_id": override.override_id,
                "document_slug": override.document_slug,
                "source_sha256": override.source_sha256,
                "claim_sha256": override.claim_sha256,
                "previous_claim_type": baseline,
                "claim_type": updated.claim_type,
                "rationale": override.rationale,
                "reviewer": override.reviewer,
                "reviewed_at": override.reviewed_at.isoformat(),
                "supporting_evidence": list(override.supporting_evidence),
                "approval": override.approval,
                "applied_by": actor,
                "statement": updated.statement,
                "changed": changed,
            },
        )
    return report
