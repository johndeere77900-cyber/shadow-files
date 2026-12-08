"""Tests for the multi-channel platform foundation.

These tests exercise the platform against a real temporary SQLite
database and real files. Media tests are skipped when the local media
toolchain is absent, and are never reported as passing without running.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from database.connection import initialize_database
from shadow_platform.channels import Branding
from shadow_platform.config import PlatformConfig
from shadow_platform.db import apply_platform_migrations, platform_version
from shadow_platform.dashboard import DashboardServer
from shadow_platform.errors import (
    CapabilityUnavailable,
    ChannelError,
    ChannelIsolationError,
    ChannelNotOperational,
    PlatformError,
    PublicationError,
)
from shadow_platform.jobs import JobQueue
from shadow_platform.orchestrator import Orchestrator, PlatformServices
from shadow_platform.schema import LATEST_VERSION
from shadow_platform.workers import WorkerRunner

DOCUMENTARY_TEXT = """The harbour warehouse fire is documented in the county incident log published in March.
Court records show the building had failed two safety inspections before the fire.
It has been alleged that the owner removed documents from the office the following morning.
Analysts believe the case is likely to remain open for several more years.
The coroner announced a formal inquest would begin in autumn according to court records.
"""

FOOTBALL_TEXT = """According to the club's official statement the midfielder signed a three year contract.
Analysts expect the transfer to reshape the midfield over the coming season.
It has been alleged that a rival club made a late approach for the player.
The league published attendance figures showing a record crowd for the fixture.
"""


class PlatformTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        config = PlatformConfig(
            root=self.root,
            database_path=self.root / "shadow.sqlite",
            storage_root=self.root / "storage",
            model_root=self.root / "models",
            credentials_root=self.root / "credentials",
            dashboard_host="127.0.0.1",
            dashboard_port=0,
            offline=True,
            ffmpeg_path=None,
            tts_voice_model=None,
            whisper_model=None,
            dashboard_token=None,
            # this suite covers the approved path: an autonomous upload is
            # attempted, and refused only because no credential exists
            autonomous_publishing_enabled=True,
        )
        self.services = PlatformServices.build(config)
        self.channels = self.services.channels
        self.created = self.channels.seed_initial_channels()
        self.documentary = self.channels.get_by_slug("shadow-files")
        self.football = self.channels.get_by_slug("football")
        self.doc_scope = self.channels.scope(self.documentary.channel_id)
        self.football_scope = self.channels.scope(self.football.channel_id)

    def tearDown(self) -> None:
        self.services.connection.close()
        self._tmp.cleanup()

    def add_research(self, scope, text: str, title: str):
        document, _ = self.services.research.add_text(
            scope, title=title, text=text, publisher="Test Archive"
        )
        claims = self.services.research.extract_claims(scope, document.document_id)
        return document, claims


class MigrationTests(unittest.TestCase):
    def test_platform_migrations_are_idempotent_and_preserve_legacy_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            connection = initialize_database(path)
            connection.execute(
                "INSERT INTO cases (case_id, title, state, created_at, updated_at) "
                "VALUES ('case-1', 'Existing case', 'RESEARCHING', "
                "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            )
            connection.commit()

            first = apply_platform_migrations(connection)
            second = apply_platform_migrations(connection)
            self.assertEqual(first, LATEST_VERSION)
            self.assertEqual(second, LATEST_VERSION)
            self.assertEqual(platform_version(connection), LATEST_VERSION)

            row = connection.execute(
                "SELECT title FROM cases WHERE case_id = 'case-1'"
            ).fetchone()
            self.assertEqual(row["title"], "Existing case")

            tables = {
                r["name"]
                for r in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            for expected in (
                "channels",
                "channel_settings",
                "research_documents",
                "research_claims",
                "platform_jobs",
                "workers",
                "assets",
                "publications",
                "analytics_metrics",
            ):
                self.assertIn(expected, tables)
            connection.close()


class ChannelTests(PlatformTestCase):
    def test_seed_creates_two_independent_profiles(self) -> None:
        slugs = [channel.slug for channel in self.channels.list_channels()]
        self.assertEqual(slugs, ["shadow-files", "football"])
        self.assertEqual(self.documentary.niche, "documentary")
        self.assertEqual(self.football.niche, "football")
        self.assertNotEqual(
            self.channels.get_branding(self.documentary.channel_id).primary_color,
            self.channels.get_branding(self.football.channel_id).primary_color,
        )

    def test_seed_is_idempotent(self) -> None:
        self.assertEqual(self.channels.seed_initial_channels(), [])
        self.assertEqual(len(self.channels.list_channels()), 2)

    def test_new_channel_needs_no_core_code_change(self) -> None:
        channel = self.channels.create_channel(
            slug="history-desk",
            name="History Desk",
            niche="documentary",
            description="Historical explainers",
            branding=Branding(
                channel_id="", primary_color="#112233", secondary_color="#ffcc00"
            ),
        )
        self.assertEqual(channel.status, "ACTIVE")
        workspace = self.channels.workspace(channel.channel_id)
        self.assertTrue(workspace.research.is_dir())
        self.assertIn("history-desk", str(workspace.root))
        self.assertEqual(
            self.channels.get_setting(channel.channel_id, "publishing_mode"),
            "human-approval",
        )

    def test_lifecycle_and_operational_guard(self) -> None:
        self.channels.suspend(self.football.channel_id)
        with self.assertRaises(ChannelNotOperational):
            self.channels.scope(self.football.channel_id, operational=True)
        self.channels.resume(self.football.channel_id)
        self.channels.archive(self.football.channel_id)
        self.assertEqual(
            self.channels.get(self.football.channel_id).status, "ARCHIVED"
        )
        self.channels.restore(self.football.channel_id)
        self.assertEqual(
            self.channels.get(self.football.channel_id).status, "ACTIVE"
        )

    def test_invalid_slug_rejected(self) -> None:
        with self.assertRaises(ChannelError):
            self.channels.create_channel(slug="Bad Slug!", name="Bad")

    def test_memory_is_isolated_and_deletable(self) -> None:
        self.channels.remember(
            self.documentary.channel_id, "format", "long-form worked"
        )
        self.channels.remember(
            self.football.channel_id, "format", "tactical boards worked"
        )
        documentary_memory = self.channels.memories(self.documentary.channel_id)
        self.assertEqual(len(documentary_memory), 1)
        self.assertIn("long-form", documentary_memory[0]["content"])
        deleted = self.channels.forget(self.documentary.channel_id)
        self.assertEqual(deleted, 1)
        self.assertEqual(self.channels.memories(self.documentary.channel_id), [])
        self.assertEqual(len(self.channels.memories(self.football.channel_id)), 1)


class ResearchIsolationTests(PlatformTestCase):
    def test_documents_deduplicate_and_claims_are_classified(self) -> None:
        document, claims = self.add_research(
            self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file"
        )
        _, created_again = self.services.research.add_text(
            self.doc_scope, title="Duplicate", text=DOCUMENTARY_TEXT
        )
        self.assertFalse(created_again)

        types = {claim.claim_type for claim in claims}
        self.assertIn("ALLEGATION", types)
        self.assertIn("OPINION", types)
        self.assertIn("VERIFIED", types)
        for claim in claims:
            self.assertEqual(claim.document_id, document.document_id)

    def test_offline_search_is_channel_scoped(self) -> None:
        self.add_research(self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file")
        self.add_research(self.football_scope, FOOTBALL_TEXT, "Transfer record")

        documentary_hits = self.services.research.search(self.doc_scope, "warehouse")
        self.assertTrue(documentary_hits)

        leaked = self.services.research.search(self.football_scope, "warehouse")
        self.assertEqual(leaked, [])

        football_hits = self.services.research.search(self.football_scope, "midfielder")
        self.assertTrue(football_hits)
        self.assertEqual(self.services.research.search(self.doc_scope, "midfielder"), [])

    def test_cross_channel_reads_are_blocked(self) -> None:
        document, _ = self.add_research(
            self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file"
        )
        self.assertIsNone(
            self.services.research.get_document(self.football_scope, document.document_id)
        )
        with self.assertRaises(PlatformError):
            self.services.research.extract_claims(
                self.football_scope, document.document_id
            )

    def test_claims_can_be_manually_reclassified(self) -> None:
        _, claims = self.add_research(
            self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file"
        )
        claim = claims[0]
        updated = self.services.research.set_claim_type(
            self.doc_scope, claim.claim_id, "CONFLICTING", notes="second source differs"
        )
        self.assertEqual(updated.claim_type, "CONFLICTING")
        with self.assertRaises(PlatformError):
            self.services.research.set_claim_type(
                self.football_scope, claim.claim_id, "VERIFIED"
            )


class StrategyAndScriptTests(PlatformTestCase):
    def test_trend_without_data_reports_no_data(self) -> None:
        snapshot = self.services.trends.snapshot(self.doc_scope)
        self.assertEqual(snapshot["topics"], [])
        self.assertTrue(snapshot["offline"])

        opportunity = self.services.trends.opportunity(self.doc_scope, "unknown topic")
        self.assertIsNone(opportunity.score)
        self.assertEqual(opportunity.freshness, "NO_DATA")

    def test_trend_score_requires_provenance_and_ages(self) -> None:
        with self.assertRaises(PlatformError):
            self.services.trends.record(
                self.doc_scope, topic="Warehouse fire", signal="search_interest",
                value=50, source="",
            )
        self.services.trends.record(
            self.doc_scope,
            topic="Warehouse fire",
            signal="search_interest",
            value=50,
            source="manual-observation",
        )
        opportunity = self.services.trends.opportunity(self.doc_scope, "Warehouse fire")
        self.assertIsNotNone(opportunity.score)
        self.assertEqual(opportunity.freshness, "FRESH")

    def test_calendar_leaves_unsupported_slots_open(self) -> None:
        from datetime import date

        calendar = self.services.strategy.plan_calendar(
            self.doc_scope, start=date(2026, 12, 8), slots=3
        )
        self.assertEqual(len(calendar), 3)
        self.assertTrue(all(slot.topic == "OPEN SLOT" for slot in calendar))

    def test_script_refuses_when_no_claims_exist(self) -> None:
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="Empty", topic="Nothing researched"
        )
        with self.assertRaises(PlatformError):
            self.services.scripts.generate(
                self.doc_scope, project_id=project_id, topic="Nothing researched"
            )

    def test_script_and_traceability(self) -> None:
        self.add_research(self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file")
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="The Warehouse Fire", topic="Warehouse fire"
        )
        script = self.services.scripts.generate(
            self.doc_scope, project_id=project_id, topic="Warehouse fire"
        )
        self.assertGreater(script.word_count, 20)
        self.assertEqual(script.version, 1)

        traceability = self.services.scripts.traceability(
            self.doc_scope, script.script_id
        )
        self.assertTrue(traceability["supported"])
        self.assertGreater(traceability["claims_linked"], 0)

        narration = " ".join(scene["narration"] for scene in script.body["scenes"])
        self.assertIn("alleged", narration.lower())
        self.assertTrue(script.body["sources"])

        second = self.services.scripts.generate(
            self.doc_scope, project_id=project_id, topic="Warehouse fire"
        )
        self.assertEqual(second.version, 2)

        approved = self.services.scripts.set_status(
            self.doc_scope, second.script_id, "APPROVED"
        )
        self.assertEqual(approved.status, "APPROVED")

    def test_script_is_channel_scoped(self) -> None:
        self.add_research(self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file")
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="The Warehouse Fire", topic="Warehouse fire"
        )
        script = self.services.scripts.generate(
            self.doc_scope, project_id=project_id, topic="Warehouse fire"
        )
        with self.assertRaises(PlatformError):
            self.services.scripts.get(self.football_scope, script.script_id)


class JobQueueTests(PlatformTestCase):
    def test_idempotent_enqueue(self) -> None:
        first = self.services.jobs.enqueue(
            kind="produce.project",
            channel_id=self.documentary.channel_id,
            payload={"project_id": "p1"},
            idempotency_key="project-p1",
        )
        second = self.services.jobs.enqueue(
            kind="produce.project",
            channel_id=self.documentary.channel_id,
            payload={"project_id": "p1"},
            idempotency_key="project-p1",
        )
        self.assertEqual(first.job_id, second.job_id)

    def test_lease_complete_and_retry_exhaustion(self) -> None:
        job = self.services.jobs.enqueue(
            kind="test.always_fails",
            channel_id=self.documentary.channel_id,
            max_attempts=2,
        )
        leased = self.services.jobs.lease(worker_id="w1")
        self.assertEqual(leased.job_id, job.job_id)
        self.assertEqual(leased.status, "RUNNING")
        self.assertIsNone(self.services.jobs.lease(worker_id="w2"))

        retried = self.services.jobs.fail(job.job_id, "w1", "boom")
        self.assertEqual(retried.status, "QUEUED")
        self.assertEqual(retried.attempts, 1)

        self.services.jobs.lease(worker_id="w1")
        failed = self.services.jobs.fail(job.job_id, "w1", "boom again")
        self.assertEqual(failed.status, "FAILED")
        events = [event["event_type"] for event in self.services.jobs.events(job.job_id)]
        self.assertIn("failed", events)

    def test_expired_lease_is_recovered(self) -> None:
        job = self.services.jobs.enqueue(
            kind="test.slow", channel_id=self.documentary.channel_id, max_attempts=3
        )
        leased = self.services.jobs.lease(worker_id="w1", lease_seconds=1)
        self.assertEqual(leased.job_id, job.job_id)

        from datetime import timedelta

        from shadow_platform.db import iso, utcnow

        self.services.connection.execute(
            "UPDATE platform_jobs SET lease_expires_at = ? WHERE job_id = ?",
            (iso(utcnow() - timedelta(seconds=30)), job.job_id),
        )
        self.services.connection.commit()

        recovered = self.services.jobs.recover_expired_leases()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].status, "QUEUED")
        self.assertIsNone(recovered[0].worker_id)

    def test_worker_runs_jobs_and_reports_capability_gap(self) -> None:
        executed: list[str] = []

        def handler(job):
            executed.append(job.job_id)
            return {"done": True}

        def unavailable(job):
            raise CapabilityUnavailable("no local model")

        runner = WorkerRunner(
            queue=self.services.jobs,
            registry=self.services.workers,
            worker_id="worker-test",
            name="test worker",
            capabilities=("test",),
            handlers={"test.ok": handler, "test.missing": unavailable},
        )
        runner.start()

        ok_job = self.services.jobs.enqueue(
            kind="test.ok", channel_id=self.documentary.channel_id
        )
        missing_job = self.services.jobs.enqueue(
            kind="test.missing", channel_id=self.documentary.channel_id, max_attempts=1
        )

        results = runner.run_batch(max_jobs=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(self.services.jobs.get(ok_job.job_id).status, "SUCCEEDED")
        failed = self.services.jobs.get(missing_job.job_id)
        self.assertEqual(failed.status, "FAILED")
        self.assertIn("capability unavailable", failed.error)
        self.assertEqual(executed, [ok_job.job_id])

    def test_queue_keeps_working_with_no_workers(self) -> None:
        job = self.services.jobs.enqueue(
            kind="produce.project", channel_id=self.football.channel_id
        )
        self.assertEqual(self.services.jobs.get(job.job_id).status, "QUEUED")
        self.assertEqual(self.services.workers.online(), [])


class PublicationGateTests(PlatformTestCase):
    def _passing_render(self, scope, project_id: str) -> str:
        import uuid

        from shadow_platform.db import iso, utcnow

        render_id = str(uuid.uuid4())
        video = self.services.channels.workspace(scope.channel_id).renders / "v.mp4"
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"0" * 20000)
        self.services.connection.execute(
            "INSERT INTO renders (render_id, channel_id, project_id, path, status, "
            "quality_report, created_at) VALUES (?, ?, ?, ?, 'COMPLETE', ?, ?)",
            (
                render_id,
                scope.channel_id,
                project_id,
                str(video),
                json.dumps({"overall": "PASS"}),
                iso(utcnow()),
            ),
        )
        self.services.connection.commit()
        return render_id

    def test_request_refused_without_passing_quality(self) -> None:
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="P", topic="T"
        )
        with self.assertRaises(PublicationError):
            self.services.publications.request(self.doc_scope, project_id=project_id)

    def test_approval_roles_and_duplicate_prevention(self) -> None:
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="P", topic="T"
        )
        self._passing_render(self.doc_scope, project_id)

        publication = self.services.publications.request(
            self.doc_scope, project_id=project_id, title="T", description="D"
        )
        self.assertEqual(publication.status, "AWAITING_APPROVAL")

        duplicate = self.services.publications.request(
            self.doc_scope, project_id=project_id, title="T", description="D"
        )
        self.assertEqual(duplicate.publication_id, publication.publication_id)

        with self.assertRaises(PublicationError):
            self.services.publications.approve(
                self.doc_scope, publication.publication_id, actor="a", role="viewer"
            )

        with self.assertRaises(PublicationError):
            self.services.publications.publish(
                self.doc_scope, publication.publication_id, actor="a"
            )

        approved = self.services.publications.approve(
            self.doc_scope, publication.publication_id, actor="owner", role="owner"
        )
        self.assertEqual(approved.status, "APPROVED")

    def test_upload_without_credentials_is_refused(self) -> None:
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="P", topic="T"
        )
        self._passing_render(self.doc_scope, project_id)
        publication = self.services.publications.request(
            self.doc_scope, project_id=project_id, title="T", description="D"
        )
        self.services.publications.approve(
            self.doc_scope, publication.publication_id, actor="owner", role="owner"
        )
        with self.assertRaises(PublicationError) as caught:
            self.services.publications.publish(
                self.doc_scope, publication.publication_id, actor="owner"
            )
        self.assertIn("no authorised YouTube credentials", str(caught.exception))

    def test_cross_channel_publication_access_blocked(self) -> None:
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="P", topic="T"
        )
        self._passing_render(self.doc_scope, project_id)
        publication = self.services.publications.request(
            self.doc_scope, project_id=project_id, title="T", description="D"
        )
        with self.assertRaises(PublicationError):
            self.services.publications.get(self.football_scope, publication.publication_id)


class AnalyticsAndModelTests(PlatformTestCase):
    def test_metric_definitions_and_growth_limits(self) -> None:
        with self.assertRaises(PlatformError):
            self.services.analytics.record(
                self.doc_scope, video_id="v1", metric="made_up_metric",
                value=1, source="test",
            )
        empty = self.services.growth.performance_report(self.doc_scope)
        self.assertEqual(empty["videos_measured"], 0)
        self.assertTrue(empty["observations"])

        self.services.analytics.record(
            self.doc_scope, video_id="v1", metric="views", value=1200, source="test"
        )
        latest = self.services.analytics.latest(self.doc_scope, "v1")
        self.assertEqual(latest["views"].value, 1200)
        self.assertTrue(latest["views"].definition)
        self.assertEqual(self.services.analytics.latest(self.football_scope, "v1"), {})

    def test_model_registry_versions_and_rollback(self) -> None:
        first = self.services.models.register(
            name="topic-ranker",
            task="ranking",
            engine="python-linear",
            version="1",
            channel_id=self.documentary.channel_id,
            evaluation={"precision": 0.5},
        )
        second = self.services.models.register(
            name="topic-ranker",
            task="ranking",
            engine="python-linear",
            version="2",
            channel_id=self.documentary.channel_id,
            evaluation={"precision": 0.7},
        )
        self.services.models.activate(second.model_id)
        active = self.services.models.active_for(
            channel_id=self.documentary.channel_id, task="ranking"
        )
        self.assertEqual(active.version, "2")

        rolled_back = self.services.models.rollback(second.model_id)
        self.assertEqual(rolled_back.version, "1")
        self.assertTrue(rolled_back.active)
        self.assertFalse(self.services.models.get(second.model_id).active)


class StorageTests(PlatformTestCase):
    def test_asset_isolation_and_licence_tracking(self) -> None:
        image = self.root / "pixel.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 40)

        asset = self.services.assets.import_file(
            self.doc_scope, image, kind="image", licence="CC0", source="test"
        )
        self.assertEqual(asset.licence, "CC0")
        self.assertTrue(Path(asset.path).is_file())
        self.assertIn("shadow-files", asset.path)

        with self.assertRaises(PlatformError):
            self.services.assets.get(self.football_scope, asset.asset_id)
        self.assertEqual(self.services.assets.list_assets(self.football_scope), [])

    def test_storage_rejects_path_traversal(self) -> None:
        from shadow_platform.errors import StorageError

        with self.assertRaises(StorageError):
            self.services.storage.put_bytes("../escape.txt", b"x")


class DashboardTests(PlatformTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.server, self.thread = DashboardServer(
            services=self.services,
            host="127.0.0.1",
            port=0,
            token="test-token",
        ).serve_in_thread()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def _request(self, path: str, *, token: bool, data: dict | None = None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Shadow-Token"] = "test-token"
        body = json.dumps(data).encode() if data is not None else None
        request = urllib.request.Request(
            self.base + path, data=body, headers=headers, method="POST" if data else "GET"
        )
        return urllib.request.urlopen(request, timeout=10)

    def test_health_requires_token_and_reports_state(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._request("/api/health", token=False)
        self.assertEqual(caught.exception.code, 401)

        with self._request("/api/health", token=True) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["channels"], 2)
        self.assertEqual(payload["schema_latest"], LATEST_VERSION)

    def test_create_channel_and_overview_via_api(self) -> None:
        with self._request(
            "/api/channels",
            token=True,
            data={"slug": "api-channel", "name": "API Channel", "niche": "general"},
        ) as response:
            created = json.loads(response.read())
        self.assertEqual(created["channel"], "api-channel")

        with self._request("/api/channels/api-channel/overview", token=True) as response:
            overview = json.loads(response.read())
        self.assertEqual(overview["channel"]["slug"], "api-channel")


MEDIA_READY = False
try:  # probe the real toolchain once
    from shadow_platform.capabilities import detect_capabilities

    _probe = detect_capabilities(
        PlatformConfig(
            root=Path(tempfile.gettempdir()),
            database_path=Path(tempfile.gettempdir()) / "probe.sqlite",
            storage_root=Path(tempfile.gettempdir()),
            model_root=Path(tempfile.gettempdir()),
            credentials_root=Path(tempfile.gettempdir()),
            dashboard_host="127.0.0.1",
            dashboard_port=0,
            offline=True,
            ffmpeg_path=None,
            tts_voice_model=None,
            whisper_model=None,
            dashboard_token=None,
        )
    )
    MEDIA_READY = _probe["video.render"].available and _probe["image.compose"].available
except Exception:  # noqa: BLE001
    MEDIA_READY = False


@unittest.skipUnless(
    MEDIA_READY, "local ffmpeg and Pillow are required for media integration tests"
)
class ProductionPipelineTests(PlatformTestCase):
    def test_full_offline_production_and_publication_gate(self) -> None:
        self.add_research(self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file")
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="The Warehouse Fire", topic="Warehouse fire"
        )

        run = Orchestrator(self.services).produce(
            self.doc_scope, project_id, actor="test", narration=False
        )

        stages = {stage.name: stage for stage in run.stages}
        self.assertEqual(stages["research"].status, "OK")
        self.assertEqual(stages["script"].status, "OK")
        self.assertEqual(stages["timeline"].status, "OK")
        self.assertEqual(stages["render"].status, "OK", stages["render"].detail)
        self.assertEqual(stages["narration"].status, "DEGRADED")

        self.assertIsNotNone(run.quality)
        self.assertEqual(run.quality.overall, "PASS", run.quality.as_dict())

        video = Path(run.render.output_path)
        self.assertTrue(video.is_file())
        self.assertGreater(video.stat().st_size, 10_000)
        self.assertEqual(run.render.width, 1920)
        self.assertEqual(run.render.height, 1080)

        self.assertIsNotNone(run.publication_id)
        publication = self.services.publications.get(
            self.doc_scope, run.publication_id
        )
        self.assertEqual(publication.status, "AWAITING_APPROVAL")

        # A different channel cannot see the produced artefacts
        with self.assertRaises(PlatformError):
            self.services.publications.get(self.football_scope, run.publication_id)

    def test_quality_control_detects_a_broken_render(self) -> None:
        from shadow_platform.production.quality import FAIL, PASS
        from shadow_platform.production.timeline import Scene, Timeline

        workspace = self.services.channels.workspace(self.doc_scope.channel_id)
        broken = workspace.renders / "broken.mp4"
        broken.write_bytes(b"not-a-video")
        timeline = Timeline(
            timeline_id="t1",
            channel_id=self.doc_scope.channel_id,
            project_id="p1",
            width=1920,
            height=1080,
            fps=30,
            scenes=(
                Scene(
                    index=0,
                    heading="H",
                    narration="Narration text.",
                    visual_direction="",
                    claim_ids=(),
                    duration=5.0,
                ),
            ),
        )
        report = self.services.quality.run(
            video_path=broken,
            timeline=timeline,
            traceability={"supported": True, "claims_linked": 1},
            narration_expected=False,
        )
        self.assertEqual(report.overall, FAIL)
        names = {check.name: check.status for check in report.checks}
        self.assertEqual(names["video.probe"], FAIL)
        self.assertEqual(names["file.integrity"], FAIL)


if __name__ == "__main__":
    unittest.main()
