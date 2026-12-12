"""Tests for durable, version-controlled editorial overrides.

The review records are ordinary JSON in Git. These tests use a real temporary
SQLite database and the real approved sources and review files, then rebuild
a second database from scratch to prove the editorial decision is restored.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from shadow_platform.config import PlatformConfig
from shadow_platform.editorial_overrides import (
    EditorialOverrideError,
    content_digest,
    load_overrides,
    reviews_root_for,
    statement_digest,
)
from shadow_platform.orchestrator import PlatformServices
from shadow_platform.research import ALLEGATION, OPINION, UNVERIFIED, VERIFIED
from shadow_platform.research_ingestion import ingest_all, ingest_channel

from tests.test_platform_foundation import PlatformTestCase

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCES = REPO_ROOT / "research" / "sources"
REVIEWS = REPO_ROOT / "research" / "reviews"

OPINION_STATEMENT = (
    "They agreed the death was probably caused by poison, but the Deputy "
    "Government Analyst tested the stomach contents and identified no poison."
)
FIRST_MATCH_STATEMENT = (
    "The opening match was a 3-3 first-leg draw between Sporting CP and "
    "FK Partizan in Lisbon."
)


def _build_services(root: Path) -> PlatformServices:
    config = PlatformConfig(
        root=root,
        database_path=root / "shadow.sqlite",
        storage_root=root / "storage",
        model_root=root / "models",
        credentials_root=root / "credentials",
        dashboard_host="127.0.0.1",
        dashboard_port=0,
        offline=True,
        ffmpeg_path=None,
        tts_voice_model=None,
        whisper_model=None,
        dashboard_token=None,
        autonomous_publishing_enabled=False,
    )
    services = PlatformServices.build(config)
    services.channels.seed_initial_channels()
    return services


def _scope(services: PlatformServices, slug: str):
    channel = services.channels.get_by_slug(slug)
    return services.channels.scope(channel.channel_id)


def _claims_by_statement(services: PlatformServices, slug: str) -> dict[str, object]:
    return {
        claim.statement: claim
        for claim in services.research.claims(_scope(services, slug))
    }


def _write_source(root: Path, channel: str, slug: str, label: str) -> None:
    directory = root / channel
    directory.mkdir(parents=True, exist_ok=True)
    body = (
        f"According to the {label} archive, the {label} case file was opened "
        f"in the year recorded by the {label} registry, and the {label} "
        "record remains available to the public. "
        f"A second {label} sentence adds enough attributed text for the "
        "classifier to keep each claim separate and complete. "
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


def _write_review(root: Path, channel: str, overrides: list[dict]) -> None:
    directory = root / channel
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "claims.json").write_text(
        json.dumps(
            {"schema_version": 1, "channel": channel, "overrides": overrides},
            indent=2,
        ),
        encoding="utf-8",
    )


def _override(
    *,
    override_id: str = "test-override",
    document_slug: str,
    source_sha256: str,
    claim_sha256: str,
    claim_type: str,
    previous_claim_type: str | None = None,
    evidence: list[str] | None = None,
    approval: dict | None = None,
) -> dict:
    record = {
        "override_id": override_id,
        "document_slug": document_slug,
        "source_uri": f"https://example.org/{document_slug}",
        "source_sha256": source_sha256,
        "claim_sha256": claim_sha256,
        "claim_type": claim_type,
        "rationale": "Editorial review of the classifier result for this claim.",
        "reviewer": "test editorial desk",
        "reviewed_at": "2026-12-12",
    }
    if previous_claim_type:
        record["previous_claim_type"] = previous_claim_type
    if evidence:
        record["supporting_evidence"] = evidence
    if approval:
        record["approval"] = approval
    return record


class RepositoryOverrideTests(PlatformTestCase):
    def test_repository_overrides_apply_to_the_right_claims(self) -> None:
        reports = {
            report.channel: report for report in ingest_all(self.services, root=SOURCES)
        }
        self.assertGreaterEqual(reports["shadow-files"].overrides_applied, 2)
        self.assertGreaterEqual(reports["football"].overrides_applied, 1)
        self.assertEqual(reports["shadow-files"].overrides_stale, 0)
        self.assertEqual(reports["football"].overrides_stale, 0)

        doc_claims = _claims_by_statement(self.services, "shadow-files")
        opinion = doc_claims[OPINION_STATEMENT]
        self.assertEqual(opinion.claim_type, UNVERIFIED)
        self.assertEqual(opinion.original_claim_type, OPINION)
        self.assertEqual(
            opinion.override_id, "somerton-cause-of-death-is-reported-speech"
        )

        verified_wallet = [
            claim
            for statement, claim in doc_claims.items()
            if statement.startswith("The man carried no wallet or papers")
        ][0]
        self.assertEqual(verified_wallet.claim_type, VERIFIED)
        self.assertEqual(verified_wallet.original_claim_type, UNVERIFIED)

        football_claims = _claims_by_statement(self.services, "football")
        opening = football_claims[FIRST_MATCH_STATEMENT]
        self.assertEqual(opening.claim_type, VERIFIED)
        self.assertEqual(opening.original_claim_type, UNVERIFIED)

        # Channel isolation: neither channel sees the other's correction.
        self.assertFalse(any("Somerton" in statement for statement in football_claims))
        self.assertFalse(
            any(
                claim.override_id == "european-cup-first-match-uefa-attribution"
                for claim in doc_claims.values()
            )
        )

        # Allegations stay allegations.
        webb = [
            claim
            for statement, claim in doc_claims.items()
            if "Carl Webb" in statement
        ]
        self.assertTrue(webb)
        self.assertEqual(webb[0].claim_type, ALLEGATION)

    def test_repeated_ingestion_reports_unchanged_not_applied(self) -> None:
        first = ingest_channel(self.services, self.doc_scope, root=SOURCES)
        self.assertGreater(first.overrides_applied, 0)

        second = ingest_channel(self.services, self.doc_scope, root=SOURCES)
        self.assertEqual(second.overrides_applied, 0)
        self.assertEqual(second.overrides_unchanged, first.overrides_applied)
        self.assertEqual(second.claims_created, 0)

        opinion = _claims_by_statement(self.services, "shadow-files")[OPINION_STATEMENT]
        self.assertEqual(opinion.claim_type, UNVERIFIED)
        self.assertEqual(opinion.original_claim_type, OPINION)

    def test_review_files_validate_before_application(self) -> None:
        overrides = load_overrides(REVIEWS, "shadow-files")
        self.assertEqual(len(overrides), 2)
        for override in overrides:
            self.assertEqual(override.reviewed_at.isoformat(), "2026-12-12")
            self.assertTrue(override.rationale)
            self.assertTrue(override.reviewer)

        # A channel with no review file simply has no corrections.
        self.assertEqual(load_overrides(REVIEWS, "not-a-channel"), [])

    def test_verified_override_needs_evidence_and_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_review(
                root,
                "shadow-files",
                [
                    _override(
                        document_slug="alpha",
                        source_sha256="0" * 64,
                        claim_sha256="1" * 64,
                        claim_type=VERIFIED,
                    )
                ],
            )
            with self.assertRaises(EditorialOverrideError) as caught:
                load_overrides(root, "shadow-files")
            self.assertIn("supporting_evidence", str(caught.exception))

    def test_cross_channel_review_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "shadow-files"
            directory.mkdir(parents=True)
            (directory / "claims.json").write_text(
                json.dumps(
                    {"schema_version": 1, "channel": "football", "overrides": []}
                ),
                encoding="utf-8",
            )
            with self.assertRaises(EditorialOverrideError) as caught:
                load_overrides(root, "shadow-files")
            self.assertIn("cannot cross channels", str(caught.exception))


class StaleOverrideTests(PlatformTestCase):
    def _prepare(self, tmp: str) -> tuple[Path, Path]:
        root = Path(tmp)
        sources = root / "sources"
        reviews = root / "reviews"
        _write_source(sources, "shadow-files", "alpha", "Alpha")
        _write_source(sources, "shadow-files", "beta", "Beta")
        ingest_channel(
            self.services,
            self.doc_scope,
            root=sources,
            reviews_root=reviews,
        )
        return sources, reviews

    def _digests(self) -> tuple[str, str, str]:
        document = [
            item
            for item in self.services.research.list_documents(self.doc_scope)
            if item.meta.get("source_slug") == "alpha"
        ][0]
        claim = self.services.research.claims(
            self.doc_scope, document_id=document.document_id
        )[0]
        return (
            document.meta["source_slug"],
            content_digest(document.text),
            statement_digest(claim.statement),
        )

    def test_changed_source_checksum_marks_override_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources, reviews = self._prepare(tmp)
            slug, source_sha, claim_sha = self._digests()
            _write_review(
                reviews,
                "shadow-files",
                [
                    _override(
                        document_slug=slug,
                        source_sha256="f" * 64,
                        claim_sha256=claim_sha,
                        claim_type="CONFLICTING",
                    )
                ],
            )
            report = ingest_channel(
                self.services,
                self.doc_scope,
                root=sources,
                reviews_root=reviews,
            )
            self.assertEqual(report.overrides_applied, 0)
            self.assertEqual(report.overrides_stale, 1)
            self.assertIn("checksum", report.overrides[0]["reason"])
            for claim in self.services.research.claims(self.doc_scope):
                self.assertNotEqual(claim.claim_type, "CONFLICTING")
            alpha = [
                item
                for item in self.services.research.list_documents(self.doc_scope)
                if item.meta.get("source_slug") == "alpha"
            ][0]
            self.assertEqual(source_sha, content_digest(alpha.text))

    def test_unknown_statement_digest_is_never_applied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources, reviews = self._prepare(tmp)
            slug, source_sha, _ = self._digests()
            _write_review(
                reviews,
                "shadow-files",
                [
                    _override(
                        document_slug=slug,
                        source_sha256=source_sha,
                        claim_sha256="e" * 64,
                        claim_type="CONFLICTING",
                    )
                ],
            )
            report = ingest_channel(
                self.services,
                self.doc_scope,
                root=sources,
                reviews_root=reviews,
            )
            self.assertEqual(report.overrides_stale, 1)
            self.assertIn("statement digest", report.overrides[0]["reason"])
            for claim in self.services.research.claims(self.doc_scope):
                self.assertNotEqual(claim.claim_type, "CONFLICTING")

    def test_previous_classification_mismatch_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources, reviews = self._prepare(tmp)
            slug, source_sha, claim_sha = self._digests()
            _write_review(
                reviews,
                "shadow-files",
                [
                    _override(
                        document_slug=slug,
                        source_sha256=source_sha,
                        claim_sha256=claim_sha,
                        claim_type="CONFLICTING",
                        previous_claim_type="ALLEGATION",
                    )
                ],
            )
            report = ingest_channel(
                self.services,
                self.doc_scope,
                root=sources,
                reviews_root=reviews,
            )
            self.assertEqual(report.overrides_stale, 1)
            self.assertIn("previous classification", report.overrides[0]["reason"])

    def test_withdrawn_source_keeps_override_but_does_not_apply_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources, reviews = self._prepare(tmp)
            slug, source_sha, claim_sha = self._digests()
            _write_review(
                reviews,
                "shadow-files",
                [
                    _override(
                        document_slug=slug,
                        source_sha256=source_sha,
                        claim_sha256=claim_sha,
                        claim_type="CONFLICTING",
                    )
                ],
            )
            ingest_channel(
                self.services,
                self.doc_scope,
                root=sources,
                reviews_root=reviews,
            )
            (sources / "shadow-files" / "alpha.md").unlink()
            report = ingest_channel(
                self.services,
                self.doc_scope,
                root=sources,
                reviews_root=reviews,
            )
            self.assertEqual(report.documents_superseded, 1)
            self.assertEqual(report.overrides_stale, 1)
            # The review file is not deleted and the original claim is kept.
            self.assertTrue((reviews / "shadow-files" / "claims.json").is_file())
            self.assertTrue(self.services.research.claims(self.doc_scope))


class FreshDatabaseReconstructionTests(unittest.TestCase):
    def test_editorial_correction_survives_a_lost_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first_root = base / "first"
            first = _build_services(first_root)
            try:
                ingest_all(first, root=SOURCES)
                first_claims = _claims_by_statement(first, "shadow-files")
                first_football = _claims_by_statement(first, "football")
                first_doc_ids = {
                    document.document_id
                    for document in first.research.list_documents(
                        _scope(first, "shadow-files")
                    )
                }
                first_channel_id = first.channels.get_by_slug(
                    "shadow-files"
                ).channel_id
                self.assertEqual(
                    first_claims[OPINION_STATEMENT].claim_type, UNVERIFIED
                )
                self.assertEqual(
                    first_claims[OPINION_STATEMENT].original_claim_type, OPINION
                )
                self.assertEqual(
                    first_claims[FIRST_MATCH_STATEMENT].claim_type
                    if FIRST_MATCH_STATEMENT in first_claims
                    else first_football[FIRST_MATCH_STATEMENT].claim_type,
                    VERIFIED,
                )
            finally:
                first.connection.close()

            # Destroy the whole runner workspace: database, storage and cache.
            shutil.rmtree(first_root)

            second = _build_services(base / "second")
            try:
                reports = {
                    report.channel: report
                    for report in ingest_all(second, root=SOURCES)
                }
                second_claims = _claims_by_statement(second, "shadow-files")
                second_football = _claims_by_statement(second, "football")
                # The second database has a new channel id, so every row id
                # differs: the decision can only have come from Git.
                self.assertNotEqual(
                    second.channels.get_by_slug("shadow-files").channel_id,
                    first_channel_id,
                )
                restored = second_claims[OPINION_STATEMENT]
                self.assertEqual(restored.claim_type, UNVERIFIED)
                self.assertEqual(
                    restored.original_claim_type, OPINION,
                    "the classifier's own result must remain available",
                )
                self.assertEqual(
                    restored.override_id,
                    "somerton-cause-of-death-is-reported-speech",
                )
                self.assertEqual(
                    second_football[FIRST_MATCH_STATEMENT].claim_type, VERIFIED
                )
                self.assertEqual(
                    second_football[FIRST_MATCH_STATEMENT].original_claim_type,
                    UNVERIFIED,
                )

                # Claim and document ids are new: the decision came from Git,
                # not from a reused row.
                second_doc_ids = {
                    document.document_id
                    for document in second.research.list_documents(
                        _scope(second, "shadow-files")
                    )
                }
                self.assertEqual(first_doc_ids & second_doc_ids, set())
                self.assertNotEqual(
                    first_claims[OPINION_STATEMENT].claim_id,
                    restored.claim_id,
                )

                # The other channel is unaffected by the shadow-files review.
                self.assertNotIn(OPINION_STATEMENT, second_football)
                self.assertEqual(
                    reports["shadow-files"].overrides_applied, 2
                )
                self.assertEqual(
                    reports["football"].overrides_applied, 1
                )
                self.assertEqual(reports["shadow-files"].overrides_stale, 0)
            finally:
                second.connection.close()

    def test_reviews_are_siblings_of_sources(self) -> None:
        source_dir = REPO_ROOT / "research" / "sources"
        self.assertEqual(reviews_root_for(source_dir), REPO_ROOT / "research" / "reviews")
        self.assertIsNone(reviews_root_for(Path(tempfile.mkdtemp())))


class OverrideRevocationTests(PlatformTestCase):
    """A correction removed from Git must stop having an effect."""

    def setUp(self) -> None:
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        base = Path(self._tmpdir.name)
        self.sources = base / "sources"
        self.reviews = base / "reviews"
        _write_source(self.sources, "shadow-files", "alpha", "Alpha")
        _write_source(self.sources, "shadow-files", "gamma", "Gamma")
        _write_source(self.sources, "football", "beta", "Beta")
        self._ingest()
        self._ingest("football")

    def _ingest(self, slug: str = "shadow-files"):
        channel = self.services.channels.get_by_slug(slug)
        return ingest_channel(
            self.services,
            self.services.channels.scope(channel.channel_id),
            root=self.sources,
            reviews_root=self.reviews,
        )

    def _claims(self, slug: str = "shadow-files", source_slug: str = "alpha"):
        channel = self.services.channels.get_by_slug(slug)
        scope = self.services.channels.scope(channel.channel_id)
        document = [
            item
            for item in self.services.research.list_documents(scope)
            if item.meta.get("source_slug") == source_slug
        ][0]
        return self.services.research.claims(
            scope, document_id=document.document_id
        )

    def _record(
        self,
        source_slug: str = "alpha",
        channel_slug: str = "shadow-files",
        *,
        claim_type: str = "CONFLICTING",
        override_id: str = "test-override",
    ) -> dict:
        channel = self.services.channels.get_by_slug(channel_slug)
        scope = self.services.channels.scope(channel.channel_id)
        document = [
            item
            for item in self.services.research.list_documents(scope)
            if item.meta.get("source_slug") == source_slug
        ][0]
        claim = self.services.research.claims(
            scope, document_id=document.document_id
        )[0]
        return _override(
            override_id=override_id,
            document_slug=source_slug,
            source_sha256=content_digest(document.text),
            claim_sha256=statement_digest(claim.statement),
            claim_type=claim_type,
        )

    def _actions(self) -> list[str]:
        return [
            event.action
            for event in self.services.audit.recent(
                channel_id=self.doc_scope.channel_id, limit=200
            )
        ]

    def test_removed_override_is_revoked_and_a_listed_one_stays(self) -> None:
        alpha_baseline = self._claims()[0].claim_type
        gamma_baseline = self._claims(source_slug="gamma")[0].claim_type
        _write_review(
            self.reviews,
            "shadow-files",
            [self._record("alpha"), self._record("gamma", override_id="gamma-override")],
        )
        first = self._ingest()
        self.assertEqual(first.overrides_applied, 2)
        self.assertEqual(self._claims()[0].claim_type, "CONFLICTING")

        # Git keeps only the gamma correction; the alpha correction is gone.
        _write_review(
            self.reviews,
            "shadow-files",
            [self._record("gamma", override_id="gamma-override")],
        )
        second = self._ingest()
        self.assertEqual(second.overrides_applied, 0)
        self.assertEqual(second.overrides_revoked, 1)
        self.assertEqual(second.overrides_unchanged, 1)

        restored = self._claims()[0]
        self.assertEqual(restored.claim_type, alpha_baseline)
        self.assertEqual(restored.original_claim_type, alpha_baseline)
        self.assertIsNone(restored.override_id)

        kept = self._claims(source_slug="gamma")[0]
        self.assertEqual(kept.claim_type, "CONFLICTING")
        self.assertEqual(kept.override_id, "gamma-override")
        self.assertEqual(kept.original_claim_type, gamma_baseline)

        revoked = [
            event
            for event in self.services.audit.recent(
                channel_id=self.doc_scope.channel_id, limit=200
            )
            if event.action == "research.editorial_override_revoked"
        ]
        self.assertEqual(len(revoked), 1)
        detail = revoked[0].detail
        self.assertEqual(detail["override_id"], "test-override")
        self.assertEqual(detail["revoked_claim_type"], "CONFLICTING")
        self.assertEqual(detail["restored_claim_type"], alpha_baseline)
        self.assertEqual(detail["original_claim_type"], alpha_baseline)
        self.assertTrue(detail["revoked_by"])
        self.assertTrue(detail["reason"])

        # A further run is idempotent: nothing is revoked twice.
        third = self._ingest()
        self.assertEqual(third.overrides_revoked, 0)
        self.assertEqual(third.overrides_unchanged, 1)
        self.assertEqual(self._claims()[0].claim_type, alpha_baseline)

    def test_empty_review_file_revokes_the_override(self) -> None:
        baseline = self._claims()[0].claim_type
        _write_review(self.reviews, "shadow-files", [self._record("alpha")])
        self.assertEqual(self._ingest().overrides_applied, 1)
        self.assertEqual(self._claims()[0].claim_type, "CONFLICTING")

        _write_review(self.reviews, "shadow-files", [])
        report = self._ingest()
        self.assertEqual(report.overrides_revoked, 1)
        self.assertEqual(report.overrides_applied, 0)
        claim = self._claims()[0]
        self.assertEqual(claim.claim_type, baseline)
        self.assertIsNone(claim.override_id)
        self.assertIn("research.editorial_override_revoked", self._actions())

        # A missing review file is not a licence to keep an obsolete override.
        (self.reviews / "shadow-files" / "claims.json").unlink()
        again = self._ingest()
        self.assertEqual(again.overrides_revoked, 0)
        self.assertEqual(self._claims()[0].claim_type, baseline)

    def test_malformed_review_file_fails_closed_and_keeps_the_override(
        self,
    ) -> None:
        baseline = self._claims()[0].claim_type
        _write_review(self.reviews, "shadow-files", [self._record("alpha")])
        self._ingest()
        (self.reviews / "shadow-files" / "claims.json").write_text(
            "{not json", encoding="utf-8"
        )
        with self.assertRaises(EditorialOverrideError):
            self._ingest()
        claim = self._claims()[0]
        self.assertEqual(claim.claim_type, "CONFLICTING")
        self.assertEqual(claim.override_id, "test-override")
        self.assertEqual(claim.original_claim_type, baseline)

    def test_revocation_does_not_cross_channels(self) -> None:
        football_baseline = self._claims("football", "beta")[0].claim_type
        _write_review(self.reviews, "shadow-files", [self._record("alpha")])
        _write_review(
            self.reviews,
            "football",
            [
                self._record(
                    "beta",
                    channel_slug="football",
                    override_id="football-override",
                )
            ],
        )
        self.assertEqual(self._ingest().overrides_applied, 1)
        self.assertEqual(self._ingest("football").overrides_applied, 1)

        _write_review(self.reviews, "shadow-files", [])
        report = self._ingest()
        self.assertEqual(report.overrides_revoked, 1)
        self.assertEqual(self._claims()[0].claim_type, self._claims()[0].original_claim_type)

        football_claim = self._claims("football", "beta")[0]
        self.assertEqual(football_claim.claim_type, "CONFLICTING")
        self.assertEqual(football_claim.override_id, "football-override")
        self.assertEqual(football_claim.original_claim_type, football_baseline)

        second = self._ingest("football")
        self.assertEqual(second.overrides_revoked, 0)
        self.assertEqual(second.overrides_unchanged, 1)
        self.assertEqual(self._claims("football", "beta")[0].claim_type, "CONFLICTING")

    def test_revocation_does_not_use_a_changed_source(self) -> None:
        _write_review(self.reviews, "shadow-files", [self._record("alpha")])
        self.assertEqual(self._ingest().overrides_applied, 1)

        # The body changes, so a new document is stored and the old one is
        # superseded. The removed correction must not move to the new claim.
        _write_source(self.sources, "shadow-files", "alpha", "Replacement")
        _write_review(self.reviews, "shadow-files", [])
        report = self._ingest()
        self.assertEqual(report.documents_superseded, 1)
        self.assertEqual(report.overrides_revoked, 0)
        self.assertEqual(report.overrides_needs_review, 1)
        self.assertNotEqual(self._claims()[0].claim_type, "CONFLICTING")
        for claim in self.services.research.claims(self.doc_scope):
            self.assertNotEqual(claim.claim_type, "CONFLICTING")
        self.assertIn(
            "research.editorial_override_needs_review", self._actions()
        )

    def test_withdrawn_source_is_reviewed_then_restored_safely(self) -> None:
        baseline = self._claims()[0].claim_type
        _write_review(self.reviews, "shadow-files", [self._record("alpha")])
        self.assertEqual(self._ingest().overrides_applied, 1)

        (self.sources / "shadow-files" / "alpha.md").unlink()
        _write_review(self.reviews, "shadow-files", [])
        report = self._ingest()
        self.assertEqual(report.overrides_revoked, 0)
        self.assertEqual(report.overrides_needs_review, 1)
        withdrawn = self._claims()[0]
        self.assertEqual(withdrawn.claim_type, "OUTDATED")
        self.assertEqual(withdrawn.override_id, "test-override")

        # The source returns: the revoked correction is restored to the
        # classifier's result, never reapplied.
        _write_source(self.sources, "shadow-files", "alpha", "Alpha")
        back = self._ingest()
        self.assertEqual(back.overrides_revoked, 1)
        claim = self._claims()[0]
        self.assertEqual(claim.claim_type, baseline)
        self.assertIsNone(claim.override_id)


class RevocationReconstructionTests(unittest.TestCase):
    def test_removed_override_does_not_return_after_a_database_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sources = base / "sources"
            reviews = base / "reviews"
            _write_source(sources, "shadow-files", "alpha", "Alpha")

            first = _build_services(base / "first")
            try:
                scope = _scope(first, "shadow-files")
                ingest_channel(first, scope, root=sources, reviews_root=reviews)
                baseline = first.research.claims(scope)[0].claim_type
                document = first.research.list_documents(scope)[0]
                claim = first.research.claims(
                    scope, document_id=document.document_id
                )[0]
                _write_review(
                    reviews,
                    "shadow-files",
                    [
                        _override(
                            document_slug="alpha",
                            source_sha256=content_digest(document.text),
                            claim_sha256=statement_digest(claim.statement),
                            claim_type="CONFLICTING",
                        )
                    ],
                )
                applied = ingest_channel(
                    first, scope, root=sources, reviews_root=reviews
                )
                self.assertEqual(applied.overrides_applied, 1)
                self.assertEqual(first.research.claims(scope)[0].claim_type, "CONFLICTING")

                _write_review(reviews, "shadow-files", [])
                revoked = ingest_channel(
                    first, scope, root=sources, reviews_root=reviews
                )
                self.assertEqual(revoked.overrides_revoked, 1)
                self.assertEqual(first.research.claims(scope)[0].claim_type, baseline)
            finally:
                first.connection.close()

            shutil.rmtree(base / "first")

            second = _build_services(base / "second")
            try:
                scope = _scope(second, "shadow-files")
                report = ingest_channel(second, scope, root=sources, reviews_root=reviews)
                self.assertEqual(report.overrides_applied, 0)
                self.assertEqual(report.overrides_revoked, 0)
                claim = second.research.claims(scope)[0]
                self.assertEqual(claim.claim_type, baseline)
                self.assertIsNone(claim.override_id)
            finally:
                second.connection.close()


if __name__ == "__main__":
    unittest.main()
