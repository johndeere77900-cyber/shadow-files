"""Shadow Files platform command-line interface."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any

from shadow_platform.channels import Branding
from shadow_platform.config import PlatformConfig
from shadow_platform.dashboard import DashboardServer
from shadow_platform.handlers import build_handlers
from shadow_platform.orchestrator import Orchestrator, PlatformServices
from shadow_platform.workers import WorkerRunner


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _services(args: argparse.Namespace) -> PlatformServices:
    config = PlatformConfig.from_env(args.root)
    return PlatformServices.build(config, probe_network=args.probe_network)


def cmd_init(args: argparse.Namespace) -> int:
    services = _services(args)
    created = services.channels.seed_initial_channels()
    _print(
        {
            "database": str(services.config.database_path),
            "storage": str(services.config.storage_root),
            "created_channels": [channel.slug for channel in created],
            "channels": [
                {"slug": c.slug, "name": c.name, "status": c.status}
                for c in services.channels.list_channels()
            ],
            "capabilities": services.capabilities.as_dict(),
        }
    )
    return 0


def cmd_capabilities(args: argparse.Namespace) -> int:
    services = _services(args)
    _print(services.capabilities.as_dict())
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    services = _services(args)
    _print(
        {
            "channels": len(services.channels.list_channels()),
            "jobs": services.jobs.stats(),
            "workers": [
                {"worker_id": w.worker_id, "status": w.status}
                for w in services.workers.list_workers()
            ],
            "storage_bytes": services.storage.usage_bytes(),
            "capabilities": {
                name: data["available"]
                for name, data in services.capabilities.as_dict().items()
            },
        }
    )
    return 0


def cmd_channels(args: argparse.Namespace) -> int:
    services = _services(args)
    _print(
        [
            {
                "channel_id": channel.channel_id,
                "slug": channel.slug,
                "name": channel.name,
                "niche": channel.niche,
                "status": channel.status,
            }
            for channel in services.channels.list_channels()
        ]
    )
    return 0


def cmd_create_channel(args: argparse.Namespace) -> int:
    services = _services(args)
    channel = services.channels.create_channel(
        slug=args.slug,
        name=args.name,
        niche=args.niche,
        description=args.description or "",
        audience=args.audience or "",
        branding=Branding(
            channel_id="",
            primary_color=args.primary_color,
            secondary_color=args.secondary_color,
            tone=args.tone,
        ),
    )
    _print({"channel_id": channel.channel_id, "slug": channel.slug})
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    document, created = services.research.add_file(
        scope,
        Path(args.path),
        capabilities=services.capabilities,
        title=args.title,
        publisher=args.publisher,
        licence=args.licence,
    )
    claims = services.research.extract_claims(scope, document.document_id)
    _print(
        {
            "document_id": document.document_id,
            "created": created,
            "claims_extracted": len(claims),
            "claim_types": {
                claim_type: sum(1 for c in claims if c.claim_type == claim_type)
                for claim_type in {c.claim_type for c in claims}
            },
            "stats": services.research.stats(scope),
        }
    )
    return 0


def cmd_ingest_approved(args: argparse.Namespace) -> int:
    from shadow_platform.research_ingestion import ingest_all, ingest_channel

    services = _services(args)
    # Seeding is idempotent; a fresh database must have the channels before
    # their approved sources can be attached to them.
    services.channels.seed_initial_channels()
    if args.channel:
        reports = [
            ingest_channel(
                services,
                services.scope(args.channel),
                root=args.root,
                actor="cli",
            )
        ]
    else:
        reports = ingest_all(services, root=args.root, actor="cli")
    _print([report.as_dict() for report in reports])
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    hits = services.research.search(scope, args.query, limit=args.limit)
    _print(
        [
            {"document_id": hit.document_id, "title": hit.title, "snippet": hit.snippet}
            for hit in hits
        ]
    )
    return 0


def cmd_claims(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    claims = services.research.claims(scope, claim_types=args.type)
    _print(
        [
            {
                "claim_id": claim.claim_id,
                "type": claim.claim_type,
                "statement": claim.statement,
            }
            for claim in claims
        ]
    )
    return 0


def cmd_trend(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    if args.topic and args.value is not None:
        services.trends.record(
            scope,
            topic=args.topic,
            signal=args.signal,
            value=args.value,
            source=args.source,
        )
    _print(services.trends.snapshot(scope))
    return 0


def cmd_ideas(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    _print([idea.as_dict() for idea in services.strategy.generate_ideas(scope)])
    return 0


def cmd_project(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    project_id = services.strategy.create_project(
        scope, title=args.title or args.topic, topic=args.topic
    )
    _print({"project_id": project_id})
    return 0


def cmd_script(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    script = services.scripts.generate(
        scope, project_id=args.project, topic=args.topic or ""
    )
    _print(
        {
            "script_id": script.script_id,
            "version": script.version,
            "word_count": script.word_count,
            "estimated_seconds": script.estimated_seconds,
            "traceability": services.scripts.traceability(scope, script.script_id),
            "body": script.body,
        }
    )
    return 0


def cmd_produce(args: argparse.Namespace) -> int:
    services = _services(args)
    scope = services.scope(args.channel)
    run = Orchestrator(services).produce(
        scope,
        args.project,
        actor=args.actor,
        narration=not args.no_narration,
    )
    _print(run.as_dict())
    return 0 if run.ok else 1


def cmd_publish(args: argparse.Namespace) -> int:
    from shadow_platform.errors import PlatformError

    services = _services(args)
    scope = services.scope(args.channel)
    try:
        if args.action == "approve":
            publication = services.publications.approve(
                scope, args.publication, actor=args.actor, role=args.role
            )
        elif args.action == "reject":
            publication = services.publications.reject(
                scope, args.publication, actor=args.actor
            )
        else:
            publication = services.publications.publish(
                scope,
                args.publication,
                actor=args.actor,
                privacy_status=args.privacy,
            )
    except PlatformError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _print(publication.as_dict())
    return 0


def cmd_package(args: argparse.Namespace) -> int:
    from shadow_platform.errors import PlatformError
    from shadow_platform.manual_publishing import (
        MANUAL_PUBLICATION_PENDING,
        MANUALLY_PUBLISHED,
        TELEGRAM_DELIVERED,
        TELEGRAM_DELIVERY_FAILED,
        TELEGRAM_DELIVERY_PENDING,
    )

    services = _services(args)
    scope = services.scope(args.channel)
    try:
        if args.action == "list":
            _print(
                [
                    package.summary()
                    for package in services.packages.list_packages(scope)
                ]
            )
            return 0

        if args.action == "build":
            publication_id = args.publication
            if not publication_id:
                publications = services.publications.list_publications(
                    scope, limit=1
                )
                if not publications:
                    print(
                        "This channel has no publication to package. Run "
                        "`produce` first or pass --publication.",
                        file=sys.stderr,
                    )
                    return 2
                publication_id = publications[0].publication_id
            package = services.packages.prepare(scope, publication_id)
        else:
            if not args.package:
                print(
                    f"--package is required for --action {args.action}.",
                    file=sys.stderr,
                )
                return 2
            if args.action == "deliver" or args.action == "retry":
                package = services.packages.deliver(
                    scope, args.package, force=args.force
                )
            elif args.action == "status":
                package = services.packages.get(scope, args.package)
            else:  # mark-published
                package = services.packages.mark_published(
                    scope,
                    args.package,
                    actor=args.actor,
                    youtube_url=args.youtube_url,
                    note=args.note,
                )
    except PlatformError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        services.connection.close()

    _print(package.as_dict())
    if package.status == TELEGRAM_DELIVERY_FAILED:
        print(f"Delivery failed: {package.error}", file=sys.stderr)
        return 2
    if package.status == TELEGRAM_DELIVERY_PENDING:
        print(f"Delivery pending: {package.error}", file=sys.stderr)
        return 1
    if package.status in {
        TELEGRAM_DELIVERED,
        MANUAL_PUBLICATION_PENDING,
        MANUALLY_PUBLISHED,
    }:
        return 0
    return 0


def _oauth_client_config(args: argparse.Namespace):
    from shadow_platform import oauth

    if args.client_secrets:
        return oauth.load_client_config(Path(args.client_secrets))

    env_id = os.getenv("SHADOW_GOOGLE_CLIENT_ID", "").strip()
    env_secret = os.getenv("SHADOW_GOOGLE_CLIENT_SECRET", "").strip()
    if env_id and env_secret:
        return oauth.OAuthClientConfig(env_id, env_secret)

    print(
        "Create a Google Cloud project, enable YouTube Data API v3, configure the "
        "OAuth consent screen and create an OAuth client of type 'Desktop app'.\n"
        "See docs/YOUTUBE_OAUTH_SETUP.md. Paste the client values below; they are "
        "not echoed, logged or written anywhere except the credential file.",
        file=sys.stderr,
    )
    client_id = input("OAuth client id: ").strip()
    client_secret = getpass.getpass("OAuth client secret (hidden): ").strip()
    return oauth.OAuthClientConfig(client_id=client_id, client_secret=client_secret)


def cmd_connect(args: argparse.Namespace) -> int:
    from shadow_platform import oauth
    from shadow_platform.errors import PlatformError

    config = PlatformConfig.from_env(args.root)
    services = PlatformServices.build(config)
    channel = services.channels.find_by_slug(args.channel)
    if channel is None:
        try:
            channel = services.channels.get(args.channel)
        except Exception:  # noqa: BLE001 - reported below
            channel = None
    if channel is None:
        print(f"Unknown channel: {args.channel}", file=sys.stderr)
        return 2

    if args.platform != "youtube":  # pragma: no cover - parser restricts this
        print(f"Platform '{args.platform}' is not implemented.", file=sys.stderr)
        return 2

    try:
        if args.action == "status":
            status = oauth.inspect_connection(config, channel.slug)
            _print(status.as_dict())
            return 0 if status.connected else 1
        if args.action == "disconnect":
            _print(oauth.disconnect(config, channel.slug))
            return 0

        scopes = oauth.scopes_for(
            monetary_analytics=args.monetary_analytics,
            identity_scope=args.identity_scope,
        )
        result = oauth.connect_youtube(
            config,
            channel.slug,
            client=_oauth_client_config(args),
            scopes=scopes,
            open_browser=not args.no_browser,
            port=args.port,
            timeout=args.timeout,
        )
        _print(result.as_dict())
        return 0
    except PlatformError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        services.connection.close()


def cmd_worker(args: argparse.Namespace) -> int:
    services = _services(args)
    handlers = build_handlers(services)
    runner = WorkerRunner(
        queue=services.jobs,
        registry=services.workers,
        worker_id=args.worker_id,
        name=args.name,
        capabilities=("video.render", "research", "publish"),
        handlers=handlers,
    )
    runner.start()
    print(f"worker {args.worker_id} online with handlers: {sorted(handlers)}")

    if args.once:
        executed = runner.run_batch(max_jobs=args.max_jobs)
        _print({"executed": [job.job_id for job in executed]})
        return 0

    import time

    try:
        while True:
            services.jobs.recover_expired_leases()
            executed = runner.run_batch(max_jobs=1)
            if not executed:
                time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    services = _services(args)
    token = args.token or services.config.dashboard_token
    if token is None and args.host not in {"127.0.0.1", "::1", "localhost"}:
        print(
            "Refusing to expose the dashboard on a public interface without "
            "SHADOW_DASHBOARD_TOKEN.",
            file=sys.stderr,
        )
        return 2
    DashboardServer(
        services=services,
        host=args.host,
        port=args.port,
        token=token,
    ).serve_forever()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shadow-platform",
        description="Shadow Files multi-channel content platform.",
    )
    parser.add_argument("--root", default=None, help="project root (default: cwd)")
    parser.add_argument(
        "--probe-network",
        action="store_true",
        help="probe internet reachability for capability reporting",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sub = subparsers.add_parser("init", help="create the database and initial channels")
    sub.set_defaults(func=cmd_init)

    sub = subparsers.add_parser("capabilities", help="report local capabilities")
    sub.set_defaults(func=cmd_capabilities)

    sub = subparsers.add_parser("health", help="platform health summary")
    sub.set_defaults(func=cmd_health)

    sub = subparsers.add_parser("channels", help="list channels")
    sub.set_defaults(func=cmd_channels)

    sub = subparsers.add_parser("create-channel", help="create a channel")
    sub.add_argument("--slug", required=True)
    sub.add_argument("--name", required=True)
    sub.add_argument("--niche", default="general", choices=["documentary", "football", "general"])
    sub.add_argument("--description")
    sub.add_argument("--audience")
    sub.add_argument("--primary-color", default="#0d0f14")
    sub.add_argument("--secondary-color", default="#c8a24a")
    sub.add_argument("--tone", default="measured")
    sub.set_defaults(func=cmd_create_channel)

    sub = subparsers.add_parser("ingest", help="ingest a research document")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--path", required=True)
    sub.add_argument("--title")
    sub.add_argument("--publisher")
    sub.add_argument("--licence", default="UNKNOWN")
    sub.set_defaults(func=cmd_ingest)

    sub = subparsers.add_parser(
        "ingest-approved",
        help="ingest the repository's approved research sources",
    )
    sub.add_argument("--channel")
    sub.add_argument("--root", help="sources root (default research/sources)")
    sub.set_defaults(func=cmd_ingest_approved)

    sub = subparsers.add_parser("search", help="offline full-text search")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--query", required=True)
    sub.add_argument("--limit", type=int, default=10)
    sub.set_defaults(func=cmd_search)

    sub = subparsers.add_parser("claims", help="list research claims")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--type", action="append", dest="type")
    sub.set_defaults(func=cmd_claims)

    sub = subparsers.add_parser("trends", help="show or record trend observations")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--topic")
    sub.add_argument("--signal", default="search_interest")
    sub.add_argument("--value", type=float)
    sub.add_argument("--source", default="manual")
    sub.set_defaults(func=cmd_trend)

    sub = subparsers.add_parser("ideas", help="rank content ideas")
    sub.add_argument("--channel", required=True)
    sub.set_defaults(func=cmd_ideas)

    sub = subparsers.add_parser("project", help="create a content project")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--topic", required=True)
    sub.add_argument("--title")
    sub.set_defaults(func=cmd_project)

    sub = subparsers.add_parser("script", help="generate a script from research")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--project", required=True)
    sub.add_argument("--topic")
    sub.set_defaults(func=cmd_script)

    sub = subparsers.add_parser("produce", help="run the production pipeline")
    sub.add_argument("--channel", required=True)
    sub.add_argument("--project", required=True)
    sub.add_argument("--actor", default="cli")
    sub.add_argument("--no-narration", action="store_true")
    sub.set_defaults(func=cmd_produce)

    sub = subparsers.add_parser("publish", help="approve, reject or upload a publication")
    sub.add_argument("action", choices=["approve", "reject", "upload"])
    sub.add_argument("--channel", required=True)
    sub.add_argument("--publication", required=True)
    sub.add_argument("--actor", default="cli")
    sub.add_argument("--role", default="owner")
    sub.add_argument("--privacy", default="private", choices=["private", "unlisted", "public"])
    sub.set_defaults(func=cmd_publish)

    sub = subparsers.add_parser(
        "package",
        help="build, deliver, retry or record a manual publishing package",
    )
    sub.add_argument("--channel", required=True)
    sub.add_argument(
        "--action",
        choices=["build", "deliver", "retry", "status", "list", "mark-published"],
        default="status",
        help="build a package, deliver/retry it, or record the manual result",
    )
    sub.add_argument("--package", help="package id")
    sub.add_argument("--publication", help="publication id (default: latest)")
    sub.add_argument("--actor", default="cli")
    sub.add_argument("--youtube-url", help="URL of the manually published video")
    sub.add_argument("--note", default="")
    sub.add_argument("--force", action="store_true", help="resend even if delivered")
    sub.set_defaults(func=cmd_package)

    sub = subparsers.add_parser(
        "connect", help="connect a channel to a publishing platform (OAuth)"
    )
    sub.add_argument("platform", choices=["youtube"])
    sub.add_argument("--channel", required=True)
    sub.add_argument(
        "--action",
        choices=["connect", "status", "disconnect"],
        default="connect",
        help="connect (default), verify the stored credential, or disable it",
    )
    sub.add_argument(
        "--client-secrets",
        help="path to the downloaded Google OAuth client JSON (desktop app)",
    )
    sub.add_argument(
        "--monetary-analytics",
        action="store_true",
        help="also request the monetary analytics scope (opt-in)",
    )
    sub.add_argument(
        "--identity-scope",
        action="store_true",
        help="also request youtube.readonly so the channel name can be verified",
    )
    sub.add_argument("--no-browser", action="store_true")
    sub.add_argument("--port", type=int, default=0, help="loopback callback port")
    sub.add_argument("--timeout", type=float, default=300.0)
    sub.set_defaults(func=cmd_connect)

    sub = subparsers.add_parser("worker", help="run a production worker")
    sub.add_argument("--worker-id", default="worker-1")
    sub.add_argument("--name", default="local worker")
    sub.add_argument("--once", action="store_true")
    sub.add_argument("--max-jobs", type=int, default=10)
    sub.add_argument("--poll-seconds", type=float, default=3.0)
    sub.set_defaults(func=cmd_worker)

    sub = subparsers.add_parser("dashboard", help="serve the operator dashboard")
    sub.add_argument("--host", default="127.0.0.1")
    sub.add_argument("--port", type=int, default=8787)
    sub.add_argument("--token", default=None)
    sub.set_defaults(func=cmd_dashboard)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
