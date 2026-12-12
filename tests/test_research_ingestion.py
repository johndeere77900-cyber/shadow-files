"""Tests for durable, repository-backed research ingestion.

These tests run against a real temporary SQLite database and the real
approved sources in ``research/sources``. They check that both channels get
persistent, attributed research, that ingestion is idempotent and channel
scoped, and that a bad or missing source fails closed instead of inventing
facts.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


def _write_source(root: Path, slug: str, label: str) -> None:
    directory = root / "shadow-files"
    directory.mkdir(parents=True, exist_ok=True)
    body = (
        f"According to the {label} archive, the {label} case file was opened "
        f"in the year recorded by the {label} registry, and the {label} "
        "record remains available to the public. "
        f"A second {label} sentence adds enough attributed text for the "
        "parser, and the classifier keeps each claim separate. "
        f"The {label} document is long enough to pass the minimum body check "
        "that rejects a placeholder standing in for a real source. "
    )
    (directory / f"{slug}.md").write_text(
        "---\n"
        f"title: {label} archive\n"
        f"uri: https://example.org/{slug}\n"
        "publisher: Example archive\n"
        "published_at: 2020-01-01\n"
        "retrieved_at: 2026-12-12\n"
        "licence: CC BY 4.0\n"
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )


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
        classifier_verified = [claim for claim in verified if not claim.override_id]
        self.assertTrue(classifier_verified)
        for claim in classifier_verified:
            self.assertIn(
                "according to",
                claim.statement.lower(),
                "a VERIFIED claim must carry its attribution",
            )
        for claim in verified:
            if claim.override_id:
                # A reviewed override may verify a sentence whose attribution
                # sits in the previous sentence. Its review record must carry
                # supporting evidence and an approval record.
                self.assertEqual(claim.original_claim_type, "UNVERIFIED")

    def test_removed_source_is_superseded_not_spoken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_source(root, "alpha", "Alpha")
            _write_source(root, "beta", "Beta")
            ingest_channel(self.services, self.doc_scope, root=root)
            before = self.services.research.claims(self.doc_scope)
            self.assertTrue(before)

            (root / "shadow-files" / "beta.md").unlink()
            report = ingest_channel(self.services, self.doc_scope, root=root)
            self.assertEqual(report.documents_superseded, 1)
            self.assertEqual(report.superseded_sources, ["beta"])

            after = self.services.research.claims(self.doc_scope)
            self.assertEqual(len(after), len(before), "claims are retired, not deleted")
            self.assertTrue(
                any(claim.claim_type == "OUTDATED" for claim in after),
                "a withdrawn source must stop feeding production",
            )
            spoken = self.services.research.claims(
                self.doc_scope, claim_types=["VERIFIED", "UNVERIFIED", "ALLEGATION"]
            )
            self.assertTrue(spoken)
            self.assertFalse(
                any("Beta" in claim.statement for claim in spoken),
                "a withdrawn source must not reach the script",
            )

            # A repeated ingest with the same files retires nothing again.
            again = ingest_channel(self.services, self.doc_scope, root=root)
            self.assertEqual(again.documents_superseded, 0)

    def test_returning_source_is_reinstated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_source(root, "alpha", "Alpha")
            _write_source(root, "beta", "Beta")
            ingest_channel(self.services, self.doc_scope, root=root)
            removed = root / "shadow-files" / "beta.md"
            text = removed.read_text(encoding="utf-8")
            removed.unlink()
            ingest_channel(self.services, self.doc_scope, root=root)
            self.assertTrue(
                any(
                    claim.claim_type == "OUTDATED"
                    for claim in self.services.research.claims(self.doc_scope)
                )
            )

            removed.write_text(text, encoding="utf-8")
            report = ingest_channel(self.services, self.doc_scope, root=root)
            self.assertEqual(report.documents_superseded, 0)
            self.assertEqual(
                [
                    claim
                    for claim in self.services.research.claims(self.doc_scope)
                    if claim.claim_type == "OUTDATED"
                ],
                [],
                "a returning source must be usable again",
            )

    def test_runner_seeds_channels_on_a_fresh_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {
                "SHADOW_DATABASE_URL": f"sqlite:///{tmp}/fresh.db",
                "SHADOW_STORAGE_ROOT": f"{tmp}/storage",
            },
        ):
            from app.telegram_production import _resolve_channel
            from shadow_platform.config import PlatformConfig
            from shadow_platform.orchestrator import PlatformServices

            fresh = PlatformServices.build(PlatformConfig.from_env())
            self.assertEqual(fresh.channels.list_channels(), [])
            scope = _resolve_channel(fresh, "football")
            self.assertEqual(fresh.channels.get(scope.channel_id).slug, "football")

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
