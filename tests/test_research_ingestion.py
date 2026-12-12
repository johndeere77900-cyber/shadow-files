"""Tests for durable, repository-backed research ingestion.

These tests run against a real temporary SQLite database and the real
approved sources in ``research/sources``. They check that both channels get
persistent, attributed research, that ingestion is idempotent and channel
scoped, and that a bad or missing source fails closed instead of inventing
facts.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from shadow_platform.research import ALLEGATION, VERIFIED
from shadow_platform.research_ingestion import (
    ResearchIngestionError,
    ingest_all,
    ingest_channel,
    load_sources,
)

from tests.test_platform_foundation import PlatformTestCase

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCES = REPO_ROOT / "research" / "sources"


class ApprovedResearchIngestionTests(PlatformTestCase):
    def test_both_channels_receive_approved_research(self) -> None:
        reports = ingest_all(self.services, root=SOURCES, actor="test")
        by_channel = {report.channel: report for report in reports}
        self.assertEqual(set(by_channel), {"shadow-files", "football"})

        for slug, scope in (
            ("shadow-files", self.doc_scope),
            ("football", self.football_scope),
        ):
            report = by_channel[slug]
            self.assertGreater(report.documents_created, 0, slug)
            self.assertGreater(report.claims_created, 0, slug)
            claims = self.services.research.claims(scope)
            self.assertGreater(len(claims), 0, slug)
            for claim in claims:
                self.assertEqual(claim.channel_id, scope.channel_id)

    def test_ingestion_is_idempotent(self) -> None:
        first = ingest_channel(self.services, self.doc_scope, root=SOURCES)
        self.assertGreater(first.documents_created, 0)
        self.assertGreater(first.claims_created, 0)

        second = ingest_channel(self.services, self.doc_scope, root=SOURCES)
        self.assertEqual(second.documents_created, 0)
        self.assertEqual(second.claims_created, 0)
        self.assertEqual(second.documents_existing, first.documents_created)

        documents = self.services.research.list_documents(self.doc_scope)
        self.assertEqual(len(documents), first.documents_created)

    def test_research_is_channel_scoped(self) -> None:
        ingest_all(self.services, root=SOURCES)
        doc_titles = {
            document.title
            for document in self.services.research.list_documents(self.doc_scope)
        }
        football_titles = {
            document.title
            for document in self.services.research.list_documents(self.football_scope)
        }
        self.assertTrue(doc_titles)
        self.assertTrue(football_titles)
        self.assertEqual(doc_titles & football_titles, set())

    def test_provenance_is_recorded(self) -> None:
        ingest_channel(self.services, self.doc_scope, root=SOURCES)
        documents = self.services.research.list_documents(self.doc_scope)
        self.assertTrue(documents)
        for document in documents:
            self.assertTrue(document.uri.startswith("https://"))
            self.assertTrue(document.publisher)
            self.assertTrue(document.meta.get("licence"))
            self.assertTrue(document.meta.get("approved"))
            self.assertEqual(document.meta.get("retrieved_at"), "2026-12-12")
            self.assertIsNotNone(document.published_at)
            self.assertEqual(document.kind, "markdown")

    def test_disputed_identification_stays_an_allegation(self) -> None:
        ingest_channel(self.services, self.doc_scope, root=SOURCES)
        claims = self.services.research.claims(self.doc_scope)
        webb = [claim for claim in claims if "Carl Webb" in claim.statement]
        self.assertTrue(webb, "the disputed identification must be ingested")
        self.assertEqual(webb[0].claim_type, ALLEGATION)

        verified = [claim for claim in claims if claim.claim_type == VERIFIED]
        self.assertTrue(verified)
        for claim in verified:
            self.assertIn(
                "according to",
                claim.statement.lower(),
                "a VERIFIED claim must carry its attribution",
            )

    def test_unknown_channel_fails_closed(self) -> None:
        with self.assertRaises(ResearchIngestionError):
            load_sources(SOURCES, "not-a-channel")

    def test_missing_front_matter_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "shadow-files"
            directory.mkdir()
            (directory / "bad.md").write_text(
                "A sentence without any provenance at all, long enough to pass "
                "the length check but with no front matter block.",
                encoding="utf-8",
            )
            with self.assertRaises(ResearchIngestionError):
                load_sources(root, "shadow-files")

    def test_short_body_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "shadow-files"
            directory.mkdir()
            (directory / "thin.md").write_text(
                "---\n"
                "title: Thin\n"
                "uri: https://example.org/thin\n"
                "publisher: Example\n"
                "retrieved_at: 2026-12-12\n"
                "licence: CC BY 4.0\n"
                "---\n"
                "Too short.\n",
                encoding="utf-8",
            )
            with self.assertRaises(ResearchIngestionError):
                load_sources(root, "shadow-files")


if __name__ == "__main__":
    unittest.main()
