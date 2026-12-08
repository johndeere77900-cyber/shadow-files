"""Job handlers that let workers execute platform work.

Handlers receive a durable job payload, so any worker can pick the job up
after a crash without losing project state.
"""

from __future__ import annotations

from typing import Any, Callable

from shadow_platform.errors import PublicationError
from shadow_platform.jobs import Job
from shadow_platform.orchestrator import Orchestrator, PlatformServices


def build_handlers(services: PlatformServices) -> dict[str, Callable[[Job], dict[str, Any]]]:
    orchestrator = Orchestrator(services)

    def produce_project(job: Job) -> dict[str, Any]:
        payload = job.payload
        scope = services.scope(payload["channel"])
        run = orchestrator.produce(
            scope,
            payload["project_id"],
            actor=payload.get("actor", "worker"),
            narration=payload.get("narration", True),
        )
        return {
            "ok": run.ok,
            "quality": run.quality.overall if run.quality else None,
            "publication_id": run.publication_id,
            "render_id": run.render_id,
            "stages": [stage.as_dict() for stage in run.stages],
        }

    def publish_publication(job: Job) -> dict[str, Any]:
        payload = job.payload
        if not services.config.autonomous_publishing_enabled:
            raise PublicationError(
                "Autonomous YouTube publishing is disabled "
                "(YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=false); the job was "
                "not uploaded. Use the Telegram manual publishing package."
            )
        scope = services.scope(payload["channel"])
        publication = services.publications.publish(
            scope,
            payload["publication_id"],
            actor=payload.get("actor", "worker"),
            privacy_status=payload.get("privacy_status", "private"),
            thumbnail_path=payload.get("thumbnail_path"),
        )
        return {"status": publication.status, "publication": publication.as_dict()}

    def ingest_document(job: Job) -> dict[str, Any]:
        payload = job.payload
        scope = services.scope(payload["channel"])
        document, created = services.research.add_file(
            scope,
            payload["path"],
            capabilities=services.capabilities,
            title=payload.get("title"),
            publisher=payload.get("publisher"),
            licence=payload.get("licence", "UNKNOWN"),
        )
        claims = services.research.extract_claims(scope, document.document_id)
        return {
            "document_id": document.document_id,
            "created": created,
            "claims": len(claims),
        }

    def deliver_package(job: Job) -> dict[str, Any]:
        payload = job.payload
        scope = services.scope(payload["channel"])
        package = services.packages.deliver(
            scope,
            payload["package_id"],
            force=bool(payload.get("force", False)),
        )
        return {
            "status": package.status,
            "delivery_method": package.delivery_method,
            "error": package.error,
            "package": package.as_dict(),
        }

    return {
        "produce.project": produce_project,
        "publish.publication": publish_publication,
        "package.deliver": deliver_package,
        "research.ingest": ingest_document,
    }
