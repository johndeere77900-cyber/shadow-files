"""Offline-first research library.

Documents are stored per channel with a SHA-256 checksum so duplicates
are not indexed twice. Full-text search uses SQLite FTS5, which works
with no network connection. PDF text extraction uses pypdf when it is
installed; DOCX extraction uses the standard library.

Claims extracted from documents keep their source document, so every
research claim is traceable to supporting material.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.scoping import ChannelScope

VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"
ALLEGATION = "ALLEGATION"
OPINION = "OPINION"
CONFLICTING = "CONFLICTING"
MISSING = "MISSING"
OUTDATED = "OUTDATED"

CLAIM_TYPES = (VERIFIED, UNVERIFIED, ALLEGATION, OPINION, CONFLICTING, MISSING, OUTDATED)

ALLEGATION_MARKERS = (
    "alleged", "allegedly", "accused", "accuses", "reportedly", "claims that",
    "claim that", "is said to", "was said to", "suspected",
)
OPINION_MARKERS = (
    "believes", "believe that", "argues", "argued", "thinks", "opinion",
    "likely", "probably", "should", "must", "seems", "appears to",
    "in my view", "analysts expect", "could be", "may have",
)
VERIFIED_MARKERS = (
    "according to", "court records", "police report", "official", "confirmed",
    "announced", "published", "reported by", "documents show", "data shows",
)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in {"script", "style"}:
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self._chunks.append(data.strip())

    @property
    def text(self) -> str:
        return "\n".join(self._chunks)


@dataclass(frozen=True)
class Document:
    document_id: str
    channel_id: str
    title: str
    uri: str
    publisher: str | None
    published_at: datetime | None
    retrieved_at: datetime
    kind: str
    checksum: str
    text: str
    meta: dict[str, Any]


@dataclass(frozen=True)
class Claim:
    claim_id: str
    channel_id: str
    document_id: str
    statement: str
    claim_type: str
    confidence: float
    created_at: datetime
    # Set only when a version-controlled editorial override changed the type.
    # ``original_claim_type`` keeps the classifier's own result for audit.
    original_claim_type: str | None = None
    override_id: str | None = None


@dataclass(frozen=True)
class SearchHit:
    document_id: str
    title: str
    snippet: str
    score: float


def _sentence_split(text: str) -> list[str]:
    normalised = re.sub(r"\s+", " ", text).strip()
    if not normalised:
        return []
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", normalised)
    return [part.strip() for part in parts if len(part.strip()) >= 30]


NEGATIONS = (
    "no", "not", "never", "none", "without", "cannot", "unconfirmed",
    "unverified", "denied", "denies", "failed to", "lacks",
)


def _has_marker(lowered: str, markers: tuple[str, ...]) -> bool:
    """Match a marker as whole words, outside a negated phrase.

    A plain substring test turns a negation into its opposite: "the
    identification remains unconfirmed" would match the verification marker
    "confirmed", and "no published report exists" would match "published".
    Both would be promoted to VERIFIED. Word boundaries and a negation guard
    keep a negated or qualified statement out of that class.
    """

    for marker in markers:
        for match in re.finditer(rf"\b{re.escape(marker)}\b", lowered):
            prefix = lowered[max(0, match.start() - 40) : match.start()]
            if any(
                re.search(rf"\b{re.escape(negation)}\b", prefix)
                for negation in NEGATIONS
            ):
                continue
            return True
    return False


def classify_sentence(sentence: str) -> tuple[str, float]:
    """Classify a sentence into the research claim vocabulary."""

    lowered = sentence.lower()
    if _has_marker(lowered, ALLEGATION_MARKERS):
        return ALLEGATION, 0.8
    if _has_marker(lowered, OPINION_MARKERS):
        return OPINION, 0.7
    if _has_marker(lowered, VERIFIED_MARKERS):
        return VERIFIED, 0.75
    return UNVERIFIED, 0.5


def extract_text_from_path(path: Path, capabilities: CapabilityRegistry) -> tuple[str, str]:
    """Return ``(text, kind)`` for a supported local document."""

    path = Path(path)
    suffix = path.suffix.lower()

    if suffix in {".txt", ".md", ".srt", ".vtt", ".csv"}:
        return path.read_text(encoding="utf-8", errors="replace"), suffix.lstrip(".")

    if suffix in {".html", ".htm"}:
        parser = _TextExtractor()
        parser.feed(path.read_text(encoding="utf-8", errors="replace"))
        return parser.text, "html"

    if suffix == ".pdf":
        capabilities.require("document.pdf")
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(path))
        pages = [page.extract_text() or "" for page in reader.pages]
        return "\n".join(pages), "pdf"

    if suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
        text = re.sub(r"</w:p>", "\n", xml)
        text = re.sub(r"<[^>]+>", "", text)
        return text, "docx"

    raise PlatformError(
        f"Unsupported research document type '{suffix or 'unknown'}'. "
        "Supported: .txt .md .csv .srt .vtt .html .pdf .docx"
    )


class ResearchLibrary:
    """Channel-scoped document library, claims and offline search."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    # -- ingestion ----------------------------------------------------

    def add_text(
        self,
        scope: ChannelScope,
        *,
        title: str,
        text: str,
        uri: str = "",
        publisher: str | None = None,
        published_at: datetime | None = None,
        kind: str = "text",
        meta: dict[str, Any] | None = None,
        retrieved_at: datetime | None = None,
    ) -> tuple[Document, bool]:
        """Store a document. Returns ``(document, created)``.

        ``retrieved_at`` records when the source was actually retrieved. It
        defaults to now, but an approved source carries its own retrieval
        date so provenance stays accurate across repeated ingests.
        """

        if not title.strip():
            raise PlatformError("Research document title is required.")
        if not text.strip():
            raise PlatformError("Research document text is empty.")

        checksum = hashlib.sha256(
            f"{scope.channel_id}\x00{text}".encode("utf-8")
        ).hexdigest()

        existing = self._connection.execute(
            "SELECT * FROM research_documents WHERE channel_id = ? AND checksum = ?",
            (scope.channel_id, checksum),
        ).fetchone()
        if existing is not None:
            return self._row_to_document(existing), False

        document_id = str(uuid4())
        now = retrieved_at or utcnow()
        self._connection.execute(
            """
            INSERT INTO research_documents (
                document_id, channel_id, title, uri, publisher, published_at,
                retrieved_at, kind, checksum, text, meta
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document_id,
                scope.channel_id,
                title.strip(),
                uri.strip(),
                publisher,
                iso(published_at) if published_at else None,
                iso(now),
                kind,
                checksum,
                text,
                json.dumps(meta or {}, sort_keys=True),
            ),
        )
        self._connection.execute(
            "INSERT INTO research_fts (document_id, channel_id, title, body) "
            "VALUES (?, ?, ?, ?)",
            (document_id, scope.channel_id, title, text),
        )
        self._connection.commit()

        document = self.get_document(scope, document_id)
        assert document is not None
        return document, True

    def add_file(
        self,
        scope: ChannelScope,
        path: str | Path,
        *,
        capabilities: CapabilityRegistry,
        title: str | None = None,
        uri: str | None = None,
        publisher: str | None = None,
        published_at: datetime | None = None,
        licence: str = "UNKNOWN",
    ) -> tuple[Document, bool]:
        source = Path(path)
        if not source.is_file():
            raise PlatformError(f"Research file does not exist: {source}")
        text, kind = extract_text_from_path(source, capabilities)
        return self.add_text(
            scope,
            title=title or source.stem.replace("_", " ").replace("-", " "),
            text=text,
            uri=uri or str(source),
            publisher=publisher,
            published_at=published_at,
            kind=kind,
            meta={"licence": licence, "filename": source.name},
        )

    # -- reads --------------------------------------------------------

    def get_document(self, scope: ChannelScope, document_id: str) -> Document | None:
        row = self._connection.execute(
            "SELECT * FROM research_documents WHERE document_id = ? AND channel_id = ?",
            (document_id, scope.channel_id),
        ).fetchone()
        return self._row_to_document(row) if row else None

    def list_documents(self, scope: ChannelScope, *, limit: int = 100) -> list[Document]:
        rows = self._connection.execute(
            "SELECT * FROM research_documents WHERE channel_id = ? "
            "ORDER BY retrieved_at DESC LIMIT ?",
            (scope.channel_id, limit),
        ).fetchall()
        return [self._row_to_document(row) for row in rows]

    def search(self, scope: ChannelScope, query: str, *, limit: int = 10) -> list[SearchHit]:
        """Offline full-text search over this channel's library only."""

        tokens = [re.sub(r"[^\w]", "", token) for token in query.split()]
        tokens = [token for token in tokens if token]
        if not tokens:
            return []

        match = " AND ".join(f'"{token}"' for token in tokens)
        rows = self._connection.execute(
            """
            SELECT f.document_id, f.title,
                   snippet(research_fts, 3, '[', ']', '…', 12) AS snippet,
                   rank
            FROM research_fts f
            WHERE research_fts MATCH ? AND f.channel_id = ?
            ORDER BY rank
            LIMIT ?
            """,
            (match, scope.channel_id, limit),
        ).fetchall()

        return [
            SearchHit(
                document_id=row["document_id"],
                title=row["title"],
                snippet=row["snippet"],
                score=float(row["rank"]),
            )
            for row in rows
        ]

    # -- claims -------------------------------------------------------

    def extract_claims(
        self,
        scope: ChannelScope,
        document_id: str,
        *,
        max_claims: int = 40,
    ) -> list[Claim]:
        document = self.get_document(scope, document_id)
        if document is None:
            raise PlatformError(
                f"Document '{document_id}' does not exist in this channel."
            )

        existing = {
            row["statement"]
            for row in self._connection.execute(
                "SELECT statement FROM research_claims WHERE channel_id = ? "
                "AND document_id = ?",
                (scope.channel_id, document_id),
            ).fetchall()
        }

        created: list[Claim] = []
        for sentence in _sentence_split(document.text)[:max_claims]:
            if sentence in existing:
                continue
            claim_type, confidence = classify_sentence(sentence)
            claim_id = str(uuid4())
            self._connection.execute(
                """
                INSERT INTO research_claims (
                    claim_id, channel_id, document_id, statement, claim_type,
                    confidence, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    claim_id,
                    scope.channel_id,
                    document_id,
                    sentence,
                    claim_type,
                    confidence,
                    "",
                    iso(utcnow()),
                ),
            )
            created.append(
                Claim(
                    claim_id=claim_id,
                    channel_id=scope.channel_id,
                    document_id=document_id,
                    statement=sentence,
                    claim_type=claim_type,
                    confidence=confidence,
                    created_at=utcnow(),
                )
            )
        self._connection.commit()
        return created

    # -- supersession --------------------------------------------------

    def retire_derived_documents(
        self, scope: ChannelScope, keep_document_ids: set[str]
    ) -> list[Document]:
        """Retire approved-source documents that no current source covers.

        A source that is removed or replaced in the repository must stop
        feeding production. Nothing is deleted: the document keeps its text,
        checksum and provenance, and its claims move to ``OUTDATED`` so the
        script engine no longer speaks them. Only documents that came from
        approved sources (``meta.approved``) are touched, and only inside
        this channel.
        """

        rows = self._connection.execute(
            "SELECT * FROM research_documents WHERE channel_id = ?",
            (scope.channel_id,),
        ).fetchall()
        retired: list[Document] = []
        for row in rows:
            document = self._row_to_document(row)
            if document.document_id in keep_document_ids:
                continue
            if not document.meta.get("approved"):
                continue
            if document.meta.get("superseded_at"):
                continue
            meta = dict(document.meta)
            meta["superseded_at"] = iso(utcnow())
            self._connection.execute(
                "UPDATE research_documents SET meta = ? "
                "WHERE document_id = ? AND channel_id = ?",
                (json.dumps(meta, sort_keys=True), document.document_id, scope.channel_id),
            )
            self._connection.execute(
                "UPDATE research_claims SET claim_type = ? "
                "WHERE document_id = ? AND channel_id = ? AND claim_type != ?",
                (OUTDATED, document.document_id, scope.channel_id, OUTDATED),
            )
            retired.append(document)
        if retired:
            self._connection.commit()
        return retired

    def reinstate_document(self, scope: ChannelScope, document_id: str) -> bool:
        """Clear a supersession when the approved source returns.

        Only claims that supersession itself marked are re-classified; a claim
        an editor set to ``OUTDATED`` with notes keeps that decision.
        """

        row = self._connection.execute(
            "SELECT * FROM research_documents WHERE document_id = ? AND channel_id = ?",
            (document_id, scope.channel_id),
        ).fetchone()
        if row is None:
            return False
        meta = json.loads(row["meta"])
        if not meta.get("superseded_at"):
            return False
        meta.pop("superseded_at", None)
        meta["reinstated_at"] = iso(utcnow())
        self._connection.execute(
            "UPDATE research_documents SET meta = ? "
            "WHERE document_id = ? AND channel_id = ?",
            (json.dumps(meta, sort_keys=True), document_id, scope.channel_id),
        )
        rows = self._connection.execute(
            "SELECT claim_id, statement FROM research_claims "
            "WHERE document_id = ? AND channel_id = ? AND claim_type = ? "
            "AND notes = ''",
            (document_id, scope.channel_id, OUTDATED),
        ).fetchall()
        for claim_row in rows:
            claim_type, _ = classify_sentence(claim_row["statement"])
            self._connection.execute(
                "UPDATE research_claims SET claim_type = ? "
                "WHERE claim_id = ? AND channel_id = ?",
                (claim_type, claim_row["claim_id"], scope.channel_id),
            )
        self._connection.commit()
        return True

    def set_claim_type(
        self,
        scope: ChannelScope,
        claim_id: str,
        claim_type: str,
        *,
        notes: str = "",
    ) -> Claim:
        if claim_type not in CLAIM_TYPES:
            raise PlatformError(f"Unknown claim type: {claim_type}")
        row = self._connection.execute(
            "SELECT * FROM research_claims WHERE claim_id = ? AND channel_id = ?",
            (claim_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(f"Claim '{claim_id}' does not exist in this channel.")
        self._connection.execute(
            "UPDATE research_claims SET claim_type = ?, notes = ? "
            "WHERE claim_id = ? AND channel_id = ?",
            (claim_type, notes, claim_id, scope.channel_id),
        )
        self._connection.commit()
        return self.get_claim(scope, claim_id)

    def apply_editorial_override(
        self,
        scope: ChannelScope,
        claim_id: str,
        claim_type: str,
        *,
        override_id: str,
        rationale: str,
    ) -> tuple[Claim, bool]:
        """Apply one reviewed editorial correction. Returns ``(claim, changed)``.

        The classifier's own result is kept in ``original_claim_type`` on the
        first application, so an audit can always compare the extracted type
        with the reviewed one. Applying the same override again changes
        nothing, so a repeated runner execution is idempotent.
        """

        if claim_type not in CLAIM_TYPES:
            raise PlatformError(f"Unknown claim type: {claim_type}")
        if not override_id.strip():
            raise PlatformError("An editorial override needs an override id.")
        row = self._connection.execute(
            "SELECT * FROM research_claims WHERE claim_id = ? AND channel_id = ?",
            (claim_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(f"Claim '{claim_id}' does not exist in this channel.")

        if row["claim_type"] == claim_type and row["override_id"] == override_id:
            return self._row_to_claim(row), False

        original = row["original_claim_type"] or row["claim_type"]
        self._connection.execute(
            "UPDATE research_claims SET claim_type = ?, notes = ?, "
            "original_claim_type = ?, override_id = ? "
            "WHERE claim_id = ? AND channel_id = ?",
            (
                claim_type,
                rationale.strip(),
                original,
                override_id.strip(),
                claim_id,
                scope.channel_id,
            ),
        )
        self._connection.commit()
        return self.get_claim(scope, claim_id), True

    def claims_with_editorial_override(
        self, scope: ChannelScope, *, limit: int = 100000
    ) -> list[Claim]:
        """Claims in this channel that carry an applied review correction."""

        rows = self._connection.execute(
            "SELECT * FROM research_claims WHERE channel_id = ? "
            "AND override_id IS NOT NULL ORDER BY created_at ASC LIMIT ?",
            (scope.channel_id, limit),
        ).fetchall()
        return [self._row_to_claim(row) for row in rows]

    def revoke_editorial_override(
        self,
        scope: ChannelScope,
        claim_id: str,
        *,
        override_id: str,
        reason: str,
    ) -> tuple[Claim, bool]:
        """Undo one applied editorial correction. Returns ``(claim, changed)``.

        The extracted classification is restored from ``original_claim_type``.
        That value stays on the row, so the audit can still show that an
        override once applied to this claim. Only ``claim_type``,
        ``override_id`` and ``notes`` change. Nothing is deleted.
        """

        row = self._connection.execute(
            "SELECT * FROM research_claims WHERE claim_id = ? AND channel_id = ?",
            (claim_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(f"Claim '{claim_id}' does not exist in this channel.")
        if row["override_id"] != override_id:
            raise PlatformError(
                f"Claim '{claim_id}' does not carry editorial override "
                f"{override_id!r}."
            )
        restored = row["original_claim_type"]
        if restored not in CLAIM_TYPES:
            raise PlatformError(
                f"Claim '{claim_id}' has no extracted classification to restore."
            )
        note = f"Editorial override {override_id} revoked: {reason}".strip()
        self._connection.execute(
            "UPDATE research_claims SET claim_type = ?, notes = ?, "
            "override_id = NULL WHERE claim_id = ? AND channel_id = ?",
            (restored, note, claim_id, scope.channel_id),
        )
        self._connection.commit()
        return self.get_claim(scope, claim_id), True

    def get_claim(self, scope: ChannelScope, claim_id: str) -> Claim:
        row = self._connection.execute(
            "SELECT * FROM research_claims WHERE claim_id = ? AND channel_id = ?",
            (claim_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(f"Claim '{claim_id}' does not exist in this channel.")
        return self._row_to_claim(row)

    def claims(
        self,
        scope: ChannelScope,
        *,
        document_id: str | None = None,
        claim_types: Iterable[str] | None = None,
        limit: int = 200,
    ) -> list[Claim]:
        clauses = ["channel_id = ?"]
        params: list[Any] = [scope.channel_id]
        if document_id is not None:
            clauses.append("document_id = ?")
            params.append(document_id)
        if claim_types is not None:
            types = list(claim_types)
            if types:
                clauses.append(f"claim_type IN ({','.join('?' for _ in types)})")
                params.extend(types)
        params.append(limit)
        rows = self._connection.execute(
            f"SELECT * FROM research_claims WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at ASC LIMIT ?",
            params,
        ).fetchall()
        return [self._row_to_claim(row) for row in rows]

    def claim_counts(self, scope: ChannelScope) -> dict[str, int]:
        rows = self._connection.execute(
            "SELECT claim_type, COUNT(*) AS total FROM research_claims "
            "WHERE channel_id = ? GROUP BY claim_type",
            (scope.channel_id,),
        ).fetchall()
        return {row["claim_type"]: int(row["total"]) for row in rows}

    def stats(self, scope: ChannelScope) -> dict[str, Any]:
        docs = self._connection.execute(
            "SELECT COUNT(*) AS total, "
            "MAX(retrieved_at) AS last_retrieved "
            "FROM research_documents WHERE channel_id = ?",
            (scope.channel_id,),
        ).fetchone()
        return {
            "documents": int(docs["total"]),
            "last_retrieved": docs["last_retrieved"],
            "claims": self.claim_counts(scope),
        }

    # -- rows ---------------------------------------------------------

    @staticmethod
    def _row_to_document(row: sqlite3.Row) -> Document:
        return Document(
            document_id=row["document_id"],
            channel_id=row["channel_id"],
            title=row["title"],
            uri=row["uri"],
            publisher=row["publisher"],
            published_at=(
                datetime.fromisoformat(row["published_at"])
                if row["published_at"]
                else None
            ),
            retrieved_at=datetime.fromisoformat(row["retrieved_at"]),
            kind=row["kind"],
            checksum=row["checksum"],
            text=row["text"],
            meta=json.loads(row["meta"]),
        )

    @staticmethod
    def _row_to_claim(row: sqlite3.Row) -> Claim:
        return Claim(
            claim_id=row["claim_id"],
            channel_id=row["channel_id"],
            document_id=row["document_id"],
            statement=row["statement"],
            claim_type=row["claim_type"],
            confidence=float(row["confidence"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            original_claim_type=row["original_claim_type"],
            override_id=row["override_id"],
        )
