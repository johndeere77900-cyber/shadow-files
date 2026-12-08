"""Integration tests: dashboard features, timeline persistence, narrated
production and worker-driven production.

Media and narration tests skip when the local engines are absent.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.request
import wave
from pathlib import Path

from shadow_platform.capabilities import _which
from shadow_platform.config import PlatformConfig
from shadow_platform.dashboard import DashboardServer
from shadow_platform.handlers import build_handlers
from shadow_platform.orchestrator import Orchestrator, PlatformServices
from shadow_platform.production.timeline import TimelineBuilder
from shadow_platform.workers import WorkerRunner

from tests.test_platform_foundation import (
    DOCUMENTARY_TEXT,
    MEDIA_READY,
    PlatformTestCase,
)


class TimelinePersistenceTests(PlatformTestCase):
    def test_timeline_is_saved_and_restored(self) -> None:
        self.add_research(self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file")
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="Timeline", topic="Warehouse fire"
        )
        script = self.services.scripts.generate(
            self.doc_scope, project_id=project_id, topic="Warehouse fire"
        )
        builder = TimelineBuilder(self.services.connection)
        timeline = builder.from_script(self.doc_scope, script)

        restored = builder.load(self.doc_scope, timeline.timeline_id)
        self.assertEqual(restored["timeline_id"], timeline.timeline_id)
        self.assertEqual(len(restored["scenes"]), len(timeline.scenes))
        self.assertAlmostEqual(
            restored["duration_seconds"], timeline.duration_seconds, places=3
        )
        latest = builder.latest_for_project(self.doc_scope, project_id)
        self.assertEqual(latest["timeline_id"], timeline.timeline_id)

        # the same timeline id is invisible from another channel
        with self.assertRaises(Exception):
            builder.load(self.football_scope, timeline.timeline_id)


class DashboardFeatureTests(PlatformTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.server, _ = DashboardServer(
            services=self.services,
            host="127.0.0.1",
            port=0,
            token="token",
        ).serve_in_thread()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def _get(self, path: str):
        request = urllib.request.Request(
            self.base + path, headers={"X-Shadow-Token": "token"}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())

    def _post(self, path: str, payload: dict):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "X-Shadow-Token": "token"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())

    def test_overview_reports_calendar_and_models(self) -> None:
        overview = self._get("/api/channels/shadow-files/overview")
        self.assertEqual(len(overview["calendar"]), 6)
        self.assertEqual(overview["calendar"][0]["topic"], "OPEN SLOT")
        self.assertEqual(overview["models"], [])
        self.assertIn("workspace", overview)

    def test_research_ingest_through_the_api(self) -> None:
        source = self.root / "case.md"
        source.write_text(DOCUMENTARY_TEXT, encoding="utf-8")
        status, payload = self._post(
            "/api/research",
            {
                "channel": "shadow-files",
                "path": str(source),
                "title": "Case notes",
                "licence": "public record",
            },
        )
        self.assertEqual(status, 201)
        self.assertTrue(payload["created"])
        self.assertGreater(payload["claims"], 0)

        overview = self._get("/api/channels/shadow-files/overview")
        self.assertEqual(overview["research"]["documents"], 1)

        status, created = self._post(
            "/api/projects", {"channel": "shadow-files", "topic": "Warehouse fire"}
        )
        self.assertEqual(status, 201)
        self.assertTrue(created["project_id"])

        # the football channel owns none of that research
        football = self._get("/api/channels/football/overview")
        self.assertEqual(football["research"]["documents"], 0)


@unittest.skipUnless(
    MEDIA_READY, "local ffmpeg and Pillow are required for this integration test"
)
class WorkerDrivenProductionTests(PlatformTestCase):
    def test_queued_production_is_executed_by_a_worker(self) -> None:
        self.add_research(self.doc_scope, DOCUMENTARY_TEXT, "Warehouse fire file")
        project_id = self.services.strategy.create_project(
            self.doc_scope, title="Queued", topic="Warehouse fire"
        )
        job = self.services.jobs.enqueue(
            kind="produce.project",
            channel_id=self.documentary.channel_id,
            payload={
                "channel": "shadow-files",
                "project_id": project_id,
                "actor": "test-worker",
                "narration": False,
            },
            max_attempts=1,
        )

        runner = WorkerRunner(
            queue=self.services.jobs,
            registry=self.services.workers,
            worker_id="test-media-worker",
            name="test media worker",
            capabilities=("video.render",),
            handlers=build_handlers(self.services),
        )
        runner.start()
        executed = runner.run_batch(max_jobs=1)

        self.assertEqual(len(executed), 1)
        finished = self.services.jobs.get(job.job_id)
        self.assertEqual(finished.status, "SUCCEEDED", finished.error)
        self.assertEqual(finished.result["ok"], True)
        self.assertEqual(finished.result["quality"], "PASS")
        self.assertIsNotNone(finished.result["publication_id"])

        events = [event["event_type"] for event in self.services.jobs.events(job.job_id)]
        self.assertEqual(events[0], "enqueued")
        self.assertIn("completed", events)


def _narration_ready() -> bool:
    model = os.getenv("SHADOW_TTS_VOICE")
    return bool(_which("piper") and model and Path(model).is_file())


@unittest.skipUnless(
    _narration_ready(),
    "set SHADOW_TTS_VOICE to a local piper .onnx model (and install piper-tts) "
    "to run the narration integration test",
)
class NarrationIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.root = root
        config = PlatformConfig(
            root=root,
            database_path=root / "db.sqlite",
            storage_root=root / "storage",
            model_root=root / "models",
            credentials_root=root / "credentials",
            dashboard_host="127.0.0.1",
            dashboard_port=0,
            offline=True,
            ffmpeg_path=None,
            tts_voice_model=os.environ["SHADOW_TTS_VOICE"],
            whisper_model=None,
            dashboard_token=None,
        )
        self.services = PlatformServices.build(config)
        self.services.channels.seed_initial_channels()
        self.scope = self.services.scope("shadow-files")

    def tearDown(self) -> None:
        self.services.connection.close()
        self._tmp.cleanup()

    def test_local_voice_produces_audible_narration_and_a_narrated_video(self) -> None:
        document, _ = self.services.research.add_text(
            self.scope, title="Narration source", text=DOCUMENTARY_TEXT
        )
        self.services.research.extract_claims(self.scope, document.document_id)
        project_id = self.services.strategy.create_project(
            self.scope, title="Narrated", topic="Warehouse fire"
        )

        run = Orchestrator(self.services).produce(
            self.scope, project_id, narration=True, actor="test"
        )
        narration_stage = next(
            stage for stage in run.stages if stage.name == "narration"
        )
        self.assertEqual(narration_stage.status, "OK", narration_stage.detail)
        self.assertEqual(run.quality.overall, "PASS")

        clips = sorted(
            (self.root / "storage" / "shadow-files" / "audio").rglob("*.wav")
        )
        self.assertTrue(clips)
        for clip in clips:
            with wave.open(str(clip), "rb") as handle:
                frames = handle.readframes(handle.getnframes())
            self.assertGreater(len(frames), 1000)
            self.assertNotEqual(set(frames), {0}, "narration clip is silent")

        self.assertTrue(Path(run.render.output_path).is_file())
        self.assertTrue(run.render.has_audio)
        self.assertGreater(run.render.duration_seconds, 5.0)


if __name__ == "__main__":
    unittest.main()
