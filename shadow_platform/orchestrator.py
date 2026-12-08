"""Platform composition root and the end-to-end production workflow.

The workflow is resumable: every stage persists its artefact, so a
failed render or a rejected quality gate can be retried from the stage
that failed instead of restarting the whole project.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shadow_platform.analytics import AnalyticsRepository, GrowthIntelligence
from shadow_platform.audit import PlatformAudit
from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.channels import ChannelService
from shadow_platform.config import PlatformConfig
from shadow_platform.db import iso, open_platform_database, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.jobs import JobQueue
from shadow_platform.manual_publishing import (
    MANUAL_PUBLICATION_PENDING,
    TELEGRAM_DELIVERED,
    ManualPublishingService,
)
from shadow_platform.models import ModelRegistry
from shadow_platform.production.assets import AssetLibrary
from shadow_platform.production.narration import NarrationEngine
from shadow_platform.production.quality import QualityController, QualityReport
from shadow_platform.production.render import RenderResult, VideoRenderer
from shadow_platform.production.subtitles import SubtitleEngine
from shadow_platform.production.thumbnails import ThumbnailStudio
from shadow_platform.production.timeline import Timeline, TimelineBuilder
from shadow_platform.publishing import PublicationService
from shadow_platform.research import ResearchLibrary
from shadow_platform.scoping import ChannelScope
from shadow_platform.scripting import ScriptEngine, ScriptRecord
from shadow_platform.storage import LocalStorage
from shadow_platform.strategy import ContentStrategy
from shadow_platform.trends import TrendIntelligence
from shadow_platform.workers import WorkerRegistry

OK = "OK"
DEGRADED = "DEGRADED"
SKIPPED = "SKIPPED"
FAILED = "FAILED"


@dataclass
class StageResult:
    name: str
    status: str
    detail: str = ""
    artifacts: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "artifacts": self.artifacts,
        }


@dataclass
class ProductionRun:
    channel_id: str
    project_id: str
    stages: list[StageResult]
    quality: QualityReport | None = None
    render: RenderResult | None = None
    publication_id: str | None = None
    script_id: str | None = None
    render_id: str | None = None
    package_id: str | None = None
    package_status: str | None = None
    ok: bool = False

    @property
    def degraded(self) -> bool:
        return any(stage.status in {DEGRADED, SKIPPED} for stage in self.stages)

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "project_id": self.project_id,
            "ok": self.ok,
            "degraded": self.degraded,
            "stages": [stage.as_dict() for stage in self.stages],
            "quality": self.quality.as_dict() if self.quality else None,
            "render": self.render.as_dict() if self.render else None,
            "publication_id": self.publication_id,
            "script_id": self.script_id,
            "render_id": self.render_id,
            "package_id": self.package_id,
            "package_status": self.package_status,
        }


class PlatformServices:
    """One place that wires the platform's components together."""

    def __init__(
        self,
        config: PlatformConfig,
        connection: sqlite3.Connection,
        capabilities: CapabilityRegistry,
    ) -> None:
        self.config = config
        self.connection = connection
        self.capabilities = capabilities

        self.channels = ChannelService(connection, config.storage_root)
        self.audit = PlatformAudit(connection)
        self.research = ResearchLibrary(connection)
        self.trends = TrendIntelligence(connection)
        self.strategy = ContentStrategy(
            connection, research=self.research, trends=self.trends
        )
        self.scripts = ScriptEngine(connection, research=self.research)
        self.assets = AssetLibrary(connection, config.storage_root)
        self.narration = NarrationEngine(config, capabilities)
        self.timelines = TimelineBuilder(connection)
        self.subtitles = SubtitleEngine()
        self.renderer = VideoRenderer(config, capabilities)
        self.thumbnails = ThumbnailStudio(capabilities)
        self.quality = QualityController(config, capabilities, connection)
        self.publications = PublicationService(connection, config)
        self.packages = ManualPublishingService(connection, config)
        self.jobs = JobQueue(connection)
        self.workers = WorkerRegistry(connection)
        self.models = ModelRegistry(connection)
        self.analytics = AnalyticsRepository(connection)
        self.growth = GrowthIntelligence(connection)
        self.storage = LocalStorage(config.storage_root)

    @classmethod
    def build(
        cls,
        config: PlatformConfig | None = None,
        *,
        probe_network: bool = False,
    ) -> "PlatformServices":
        resolved = config or PlatformConfig.from_env()
        connection = open_platform_database(resolved)
        capabilities = CapabilityRegistry.detect(
            resolved, probe_network=probe_network
        )
        return cls(resolved, connection, capabilities)

    def scope(self, channel_slug_or_id: str, *, operational: bool = True) -> ChannelScope:
        channel = self.channels.find_by_slug(channel_slug_or_id)
        if channel is None:
            channel = self.channels.get(channel_slug_or_id)
        return self.channels.scope(channel.channel_id, operational=operational)


class Orchestrator:
    """Runs the production lifecycle for one content project."""

    def __init__(self, services: PlatformServices) -> None:
        self.services = services

    def produce(
        self,
        scope: ChannelScope,
        project_id: str,
        *,
        actor: str = "system",
        narration: bool = True,
        thumbnail_variants: tuple[str, ...] = ("bold", "split"),
        request_publication: bool = True,
    ) -> ProductionRun:
        services = self.services
        stages: list[StageResult] = []
        run = ProductionRun(channel_id=scope.channel_id, project_id=project_id, stages=stages)

        project = self._project(scope, project_id)
        workspace = services.channels.workspace(scope.channel_id)
        branding = services.channels.get_branding(scope.channel_id)
        channel = services.channels.get(scope.channel_id)

        # 1. research ---------------------------------------------------
        claims = services.research.claims(
            scope,
            claim_types=["VERIFIED", "UNVERIFIED", "ALLEGATION"],
            limit=60,
        )
        if not claims:
            stages.append(
                StageResult(
                    "research",
                    FAILED,
                    "No research claims exist for this channel. Ingest sources and "
                    "extract claims before producing; the pipeline will not invent "
                    "facts.",
                )
            )
            self._set_status(scope, project_id, "BLOCKED")
            return run
        stage = StageResult("research", OK, f"{len(claims)} claims available")
        stages.append(stage)

        # 2. script -----------------------------------------------------
        script = self._prepare_script(scope, project_id, project["topic"], actor)
        run.script_id = script.script_id
        stages.append(
            StageResult(
                "script",
                OK,
                f"script v{script.version} ({script.status}, {script.word_count} words)",
                {"script_id": script.script_id, "version": script.version},
            )
        )

        # 3. narration --------------------------------------------------
        narration_paths: dict[int, str] = {}
        if narration and services.narration.available():
            audio_dir = workspace.audio / project_id
            for scene in script.body["scenes"]:
                clip = services.narration.synthesize(
                    scene["narration"], audio_dir / f"scene-{scene['index']:03d}.wav"
                )
                narration_paths[int(scene["index"])] = str(clip.path)
            stages.append(
                StageResult(
                    "narration",
                    OK,
                    f"{len(narration_paths)} scene clips via {services.narration.describe()}",
                )
            )
        else:
            stages.append(
                StageResult(
                    "narration",
                    DEGRADED,
                    "Local voice model unavailable; rendering a silent narration "
                    "track. " + services.narration.describe(),
                )
            )

        # 4. timeline ---------------------------------------------------
        timeline = services.timelines.from_script(
            scope, script, narration_paths=narration_paths
        )
        stages.append(
            StageResult(
                "timeline",
                OK,
                f"{len(timeline.scenes)} scenes, {timeline.duration_seconds}s",
                {"timeline_id": timeline.timeline_id},
            )
        )

        # 5. subtitles --------------------------------------------------
        srt_path = workspace.renders / project_id / "subtitles.srt"
        services.subtitles.write_srt(timeline, srt_path)
        services.subtitles.write_vtt(timeline, srt_path.with_suffix(".vtt"))
        validation = services.subtitles.validate(timeline, srt_path)
        stages.append(
            StageResult(
                "subtitles",
                OK if validation["valid"] else FAILED,
                json.dumps(validation, sort_keys=True),
                {"srt": str(srt_path)},
            )
        )

        # 6. thumbnails -------------------------------------------------
        thumbnails = []
        thumb_stage_status = OK
        try:
            thumbnails = services.thumbnails.build(
                output_dir=workspace.thumbnails / project_id,
                title=script.body["title"],
                channel_name=channel.name,
                primary_color=branding.primary_color,
                secondary_color=branding.secondary_color,
                variants=thumbnail_variants,
            )
            stages.append(
                StageResult(
                    "thumbnails",
                    OK,
                    f"{len(thumbnails)} variants",
                    {"paths": [thumb.path for thumb in thumbnails]},
                )
            )
        except Exception as exc:  # capability or font problem, reported
            thumb_stage_status = DEGRADED
            stages.append(
                StageResult(
                    "thumbnails", DEGRADED, f"thumbnail generation unavailable: {exc}"
                )
            )

        thumbnail_path = thumbnails[0].path if thumbnails else None

        # 7. render -----------------------------------------------------
        video_path = workspace.renders / project_id / "video.mp4"
        try:
            render = services.renderer.render(
                timeline,
                video_path,
                work_dir=workspace.renders / project_id / "build",
                thumbnail=thumbnail_path,
                subtitle_path=str(srt_path),
            )
        except Exception as exc:
            stages.append(StageResult("render", FAILED, str(exc)))
            self._set_status(scope, project_id, "PRODUCTION_FAILED")
            services.audit.record(
                actor=actor,
                action="production.render",
                target=project_id,
                channel_id=scope.channel_id,
                result="FAILED",
                detail={"error": str(exc)},
            )
            return run

        run.render = render
        stages.append(
            StageResult(
                "render",
                OK if render.ok else FAILED,
                f"{render.duration_seconds}s {render.width}x{render.height}",
                {"path": render.output_path},
            )
        )
        if not render.ok:
            self._set_status(scope, project_id, "PRODUCTION_FAILED")
            return run

        # 8. quality control -------------------------------------------
        traceability = services.scripts.traceability(scope, script.script_id)
        quality = services.quality.run(
            video_path=render.output_path or video_path,
            timeline=timeline,
            subtitle_path=srt_path,
            thumbnail_path=thumbnail_path,
            traceability=traceability,
            asset_licences=None,
            narration_expected=bool(narration_paths),
        )
        run.quality = quality
        stages.append(
            StageResult(
                "quality",
                OK if quality.overall == "PASS" else FAILED,
                f"overall {quality.overall}",
                {
                    check.name: check.status
                    for check in quality.checks
                },
            )
        )

        run.render_id = self._record_render(scope, project_id, render, quality)

        # 9. publication gate ------------------------------------------
        if quality.overall == "PASS" and request_publication:
            publication = services.publications.request(
                scope,
                project_id=project_id,
                render_id=run.render_id,
                title=script.body["title"],
                description=script.body["description"],
                tags=script.body["tags"],
                thumbnail_path=thumbnail_path,
            )
            run.publication_id = publication.publication_id
            stages.append(
                StageResult(
                    "publication",
                    OK,
                    f"awaiting human approval ({publication.publication_id})",
                )
            )
            if services.config.autonomous_publishing_enabled:
                self._set_status(scope, project_id, "AWAITING_APPROVAL")
                stages.append(
                    StageResult(
                        "package",
                        SKIPPED,
                        "autonomous publishing is enabled; no manual package built",
                    )
                )
            else:
                # Manual publishing mode: the production is complete, so the
                # package is assembled and delivered. Nothing is uploaded.
                self._set_status(scope, project_id, "PRODUCTION_COMPLETE")
                try:
                    package = services.packages.prepare(
                        scope, publication.publication_id
                    )
                    run.package_id = package.package_id
                    stages.append(
                        StageResult(
                            "package",
                            OK,
                            f"{package.status} ({package.package_id})",
                            {"package_id": package.package_id},
                        )
                    )
                    package = services.packages.deliver(scope, package.package_id)
                    run.package_status = package.status
                    delivered = package.status in {
                        TELEGRAM_DELIVERED,
                        MANUAL_PUBLICATION_PENDING,
                    }
                    stages.append(
                        StageResult(
                            "telegram",
                            OK if delivered else DEGRADED,
                            package.status
                            + (f": {package.error}" if package.error else ""),
                            {
                                "package_id": package.package_id,
                                "delivery_method": package.delivery_method,
                            },
                        )
                    )
                except Exception as exc:  # package failure never loses the render
                    run.package_status = "PACKAGE_FAILED"
                    stages.append(StageResult("package", DEGRADED, str(exc)))
                    services.audit.record(
                        actor=actor,
                        action="package.prepare",
                        target=project_id,
                        channel_id=scope.channel_id,
                        result="FAILED",
                        detail={"error": str(exc)},
                    )
        elif quality.overall == "PASS":
            self._set_status(scope, project_id, "QC_PASSED")
        else:
            self._set_status(scope, project_id, "QC_FAILED")
            stages.append(
                StageResult(
                    "publication",
                    "BLOCKED",
                    "Quality control did not pass; publication request refused.",
                )
            )

        run.ok = quality.overall == "PASS"
        services.audit.record(
            actor=actor,
            action="production.run",
            target=project_id,
            channel_id=scope.channel_id,
            result="OK" if run.ok else "QC_FAILED",
            detail={
                "render_id": run.render_id,
                "quality": quality.overall,
                "degraded": run.degraded,
            },
        )
        return run

    # -- helpers ------------------------------------------------------

    def _prepare_script(
        self,
        scope: ChannelScope,
        project_id: str,
        topic: str,
        actor: str,
    ) -> ScriptRecord:
        existing = self.services.scripts.list_scripts(scope, project_id=project_id)
        approved = [script for script in existing if script.status == "APPROVED"]
        if approved:
            return approved[0]
        if existing:
            return existing[0]
        return self.services.scripts.generate(scope, project_id=project_id, topic=topic)

    def _project(self, scope: ChannelScope, project_id: str) -> dict[str, Any]:
        row = self.services.connection.execute(
            "SELECT * FROM content_projects WHERE project_id = ? AND channel_id = ?",
            (project_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(
                f"Project '{project_id}' does not exist in this channel."
            )
        return dict(row)

    def _set_status(self, scope: ChannelScope, project_id: str, status: str) -> None:
        self.services.connection.execute(
            "UPDATE content_projects SET status = ?, updated_at = ? "
            "WHERE project_id = ? AND channel_id = ?",
            (status, iso(utcnow()), project_id, scope.channel_id),
        )
        self.services.connection.commit()

    def _record_render(
        self,
        scope: ChannelScope,
        project_id: str,
        render: RenderResult,
        quality: QualityReport,
    ) -> str:
        import uuid

        render_id = str(uuid.uuid4())
        self.services.connection.execute(
            """
            INSERT INTO renders (
                render_id, channel_id, project_id, path, status,
                duration_seconds, width, height, has_audio, quality_report,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                render_id,
                scope.channel_id,
                project_id,
                render.output_path or "",
                "COMPLETE" if render.ok else "FAILED",
                render.duration_seconds,
                render.width,
                render.height,
                1 if render.has_audio else 0,
                quality.to_json(),
                iso(utcnow()),
            ),
        )
        self.services.connection.commit()
        return render_id


def file_checksum(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
