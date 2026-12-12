"""Shadow Files Telegram production runner.

This module is invoked by the ``Shadow Files Telegram Production`` GitHub
Actions workflow (``.github/workflows/telegram_production.yml``). It is a
thin adapter over the existing ``shadow_platform`` production engine: it
claims the durable request, resumes or runs ``Orchestrator.produce()``, and
reports the result through the authenticated callback contract.

Durable request state lives in the Cloudflare Worker's R2 bucket, not in the
Actions runner. A repeated ``request_id`` therefore never starts a second
production job, and an interrupted run resumes from the project and package
ids that the durable record already holds.

It never uploads to YouTube and never enables autonomous publishing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from shadow_platform.config import PlatformConfig
from shadow_platform.jobs import SUCCEEDED
from shadow_platform.orchestrator import Orchestrator, PlatformServices
from shadow_platform.research_ingestion import (
    ResearchIngestionError,
    ingest_channel,
)
from shadow_platform.scoping import ChannelScope

CALLBACK_PATH = "/v1/production/callback"
REVIEW_READY_STATUSES = {"TELEGRAM_DELIVERED", "MANUAL_PUBLICATION_PENDING"}
REQUEST_PATH = "/v1/production/requests/{request_id}"


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _validate_inputs() -> dict[str, str]:
    request_id = _env("REQUEST_ID")
    chat_id = _env("CHAT_ID")
    user_id = _env("USER_ID")
    conversation_id = _env("CONVERSATION_ID")
    message = _env("MESSAGE")
    operation = _env("OPERATION", "produce") or "produce"
    update_id = _env("TELEGRAM_UPDATE_ID")

    if not request_id:
        raise ValueError("REQUEST_ID is required")
    if not chat_id:
        raise ValueError("CHAT_ID is required")
    if not user_id:
        raise ValueError("USER_ID is required")
    if not conversation_id:
        raise ValueError("CONVERSATION_ID is required")
    if not message:
        raise ValueError("MESSAGE is required")
    if operation not in {"produce", "status"}:
        raise ValueError("OPERATION must be 'produce' or 'status'")
    if conversation_id != f"telegram:{chat_id}:{user_id}":
        raise ValueError("CONVERSATION_ID does not match CHAT_ID/USER_ID")
    return {
        "request_id": request_id,
        "chat_id": chat_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "message": message,
        "operation": operation,
        "update_id": update_id,
    }


def _identity(inputs: dict[str, str]) -> dict[str, str]:
    return {
        "chat_id": inputs["chat_id"],
        "user_id": inputs["user_id"],
        "conversation_id": inputs["conversation_id"],
    }


def _signed_api(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    """Call the Worker with the callback HMAC convention.

    The canonical string is ``METHOD\\npath\\ntimestamp\\nsha256(body)`` with a
    unix-seconds timestamp, exactly like the callback contract.
    """

    base = _env("CALLBACK_URL").rstrip("/")
    secret = _env("CALLBACK_SECRET")
    if not base or not secret:
        raise RuntimeError("CALLBACK_URL/CALLBACK_SECRET are required")
    data = b"" if payload is None else json.dumps(payload, sort_keys=True).encode("utf-8")
    ts = str(int(time.time()))
    digest = hashlib.sha256(data).hexdigest()
    signature = hmac.new(
        secret.encode("utf-8"),
        f"{method.upper()}\n{path}\n{ts}\n{digest}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "content-type": "application/json",
        "x-shadow-timestamp": ts,
        "x-shadow-signature": signature,
    }
    request = urllib.request.Request(
        base + path,
        data=data if payload is not None else None,
        headers=headers,
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                body = {"raw": raw[:300]}
            return response.status, body
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw[:300]}
        return exc.code, body
    except urllib.error.URLError as exc:
        return 0, {"error": str(exc)[:300]}


def _claim(inputs: dict[str, str]) -> tuple[int, dict[str, Any]]:
    return _signed_api(
        "POST",
        REQUEST_PATH.format(request_id=inputs["request_id"]) + "/claim",
        _identity(inputs) | {"operation": inputs["operation"]},
    )


def _record(inputs: dict[str, str], **fields: Any) -> tuple[int, dict[str, Any]]:
    payload = _identity(inputs) | {key: value for key, value in fields.items() if value is not None}
    status, body = _signed_api(
        "POST",
        REQUEST_PATH.format(request_id=inputs["request_id"]) + "/progress",
        payload,
    )
    if status != 200:
        raise RuntimeError(f"request state update failed ({status}): {body}")
    return status, body


def _callback(
    inputs: dict[str, str],
    event: str,
    detail: str,
    result: dict[str, Any] | None = None,
    progress: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Send one authenticated production callback event."""

    if event not in {"progress", "completed", "failed"}:
        raise ValueError(f"invalid callback event: {event}")
    body_obj: dict[str, Any] = {
        "event": event,
        "request_id": inputs["request_id"],
        "telegram_update_id": inputs.get("update_id", ""),
        "conversation_id": inputs["conversation_id"],
        "chat_id": inputs["chat_id"],
        "user_id": inputs["user_id"],
        "detail": detail,
    }
    if progress:
        body_obj["progress"] = progress
    if result:
        body_obj["result"] = result

    status, body = _signed_api("POST", CALLBACK_PATH, body_obj)
    print(f"callback {event}: {status} {json.dumps(body, sort_keys=True)[:300]}")
    return status, body


def _resolve_channel(services: PlatformServices, preferred: str | None) -> ChannelScope:
    """Resolve the channel of a production request, fail closed.

    A fresh Actions runner starts with an empty SQLite file, so the seeded
    channel profiles may not exist yet. Seeding is idempotent and must run
    before the slug lookup; otherwise every cold run with an explicit channel
    fails with "channel is not registered".
    """

    try:
        services.channels.seed_initial_channels()
    except Exception as exc:  # noqa: BLE001 - routing must fail closed
        raise RuntimeError(f"channel seeding failed: {exc}") from exc

    if preferred:
        channel = services.channels.find_by_slug(preferred)
        if channel is None:
            raise RuntimeError(f"channel '{preferred}' is not registered")
        if channel.status != "ACTIVE":
            raise RuntimeError(
                f"channel '{preferred}' is {channel.status.lower()}, not active"
            )
        return services.channels.scope(channel.channel_id)
    channels = services.channels.list_channels(status="ACTIVE")
    target = None
    for channel in channels:
        if getattr(channel, "slug", None) == "shadow-files":
            target = channel
            break
    if target is None and channels:
        target = channels[0]
    if target is None:
        raise RuntimeError("No channel available for production")
    return services.channels.scope(target.channel_id)


def _package_result(
    package_id: str | None,
    package_status: str | None,
    project_id: str | None,
    channel_slug: str,
    job_id: str | None = None,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "project_id": project_id,
        "package_id": package_id,
        "package_status": package_status,
        "channel": channel_slug,
    }


PREFLIGHT_CAPABILITIES = ("video.render", "image.compose")


def _preflight(services: PlatformServices, scope: ChannelScope) -> list[str]:
    """Check every capability that production needs before it starts.

    A missing capability is reported as a precise, sanitized reason. The
    request fails instead of starting a long render that cannot finish.
    """

    missing: list[str] = []
    for name in PREFLIGHT_CAPABILITIES:
        capability = services.capabilities.get(name)
        if not capability.available:
            missing.append(f"{name} unavailable ({capability.detail})")
    claims = services.research.claims(
        scope,
        claim_types=["VERIFIED", "UNVERIFIED", "ALLEGATION"],
        limit=1,
    )
    if not claims:
        missing.append(
            "research has no claims for this channel; ingest approved sources "
            "before producing (the engine will not invent facts)"
        )
    return missing


def _report_existing_package(
    inputs: dict[str, str],
    claim: dict[str, Any],
    package_id: str,
    channel_slug: str,
) -> int:
    """A package already exists for this request: never build a second one."""

    project_id = claim.get("project_id")
    package_status = claim.get("package_status")
    result = _package_result(package_id, package_status, project_id, channel_slug)
    status, _ = _callback(
        inputs,
        "completed",
        "existing review package",
        result,
        progress={"stage": "verify", "percent": 90},
    )
    return 0 if 200 <= status < 300 else 1


def main() -> int:
    try:
        inputs = _validate_inputs()
    except ValueError as exc:
        print(f"invalid inputs: {exc}", file=sys.stderr)
        return 2

    if inputs["operation"] == "status":
        status, body = _signed_api(
            "GET", REQUEST_PATH.format(request_id=inputs["request_id"])
        )
        print(json.dumps(body, sort_keys=True))
        return 0 if status == 200 else 1

    status, claim = _claim(inputs)
    if status != 200:
        print(f"claim failed ({status}): {claim}", file=sys.stderr)
        return 1
    action = claim.get("action")
    if action == "skip":
        print(
            f"request {inputs['request_id']} is {claim.get('status')}; "
            "no new production job started"
        )
        return 0

    os.environ.setdefault("YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED", "false")
    config = PlatformConfig.from_env()
    services = PlatformServices.build(config)
    try:
        scope = _resolve_channel(services, claim.get("channel"))
        channel = services.channels.get(scope.channel_id)
    except Exception as exc:  # noqa: BLE001 - channel routing must fail closed
        detail = f"channel routing failed: {exc}"
        print(detail, file=sys.stderr)
        _callback(
            inputs,
            "failed",
            detail[:500],
            _package_result(None, None, claim.get("project_id"), ""),
        )
        return 1
    channel_slug = channel.slug
    if claim.get("channel") and claim["channel"] != channel_slug:
        detail = "channel does not match the durable request"
        print(detail, file=sys.stderr)
        _callback(
            inputs,
            "failed",
            detail,
            _package_result(None, None, claim.get("project_id"), channel_slug),
        )
        return 1

    package_id = claim.get("package_id")
    if package_id:
        return _report_existing_package(inputs, claim, package_id, channel_slug)

    # Durable research ingestion: the approved sources for this channel live in
    # the repository, so a fresh runner gets real, attributed research without
    # depending on a cache that can be evicted. Ingestion is idempotent.
    try:
        ingestion = ingest_channel(services, scope, actor="telegram")
        print(
            "research ingestion: "
            + json.dumps(ingestion.as_dict(), sort_keys=True)[:800]
        )
        _record(inputs, channel=channel_slug, stage="research")
    except (ResearchIngestionError, RuntimeError) as exc:
        detail = f"research ingestion failed: {exc}"
        print(detail, file=sys.stderr)
        _callback(
            inputs,
            "failed",
            detail[:500],
            _package_result(None, None, claim.get("project_id"), channel_slug),
        )
        return 1

    # Production preflight: refuse to start expensive work when a required
    # capability or the research baseline is missing.
    missing = _preflight(services, scope)
    if missing:
        detail = "production preflight failed: " + "; ".join(missing)
        print(detail, file=sys.stderr)
        _callback(
            inputs,
            "failed",
            detail[:500],
            _package_result(None, None, claim.get("project_id"), channel_slug),
        )
        return 1
    if not services.narration.available():
        print("narration unavailable; rendering a silent review video")
        _record(inputs, channel=channel_slug, stage="preflight")

    # Durable job record (idempotent by request_id inside this database).
    job_queue = services.jobs
    job = job_queue.enqueue(
        kind="telegram_production",
        channel_id=scope.channel_id,
        payload={
            "request_id": inputs["request_id"],
            "conversation_id": inputs["conversation_id"],
            "message": inputs["message"],
            "project_id": claim.get("project_id"),
        },
        idempotency_key=inputs["request_id"],
        max_attempts=2,
    )
    print(f"job {job.job_id} status={job.status}")

    if job.status == SUCCEEDED:
        result = job.result or {}
        completed_package = result.get("package_id")
        if completed_package:
            status, _ = _callback(
                inputs,
                "completed",
                "already completed",
                _package_result(
                    completed_package,
                    result.get("package_status"),
                    result.get("project_id") or claim.get("project_id"),
                    channel_slug,
                    job.job_id,
                ),
                progress={"stage": "verify", "percent": 90},
            )
            return 0 if 200 <= status < 300 else 1
        print("job already succeeded without a package", file=sys.stderr)
        return 1

    project_id = claim.get("project_id")
    if not project_id:
        project_id = services.strategy.create_project(
            scope,
            title=inputs["message"][:120],
            topic=inputs["message"],
            actor="telegram",
        )
        print(f"project {project_id}")
        try:
            _record(inputs, channel=channel_slug, project_id=project_id)
        except RuntimeError as exc:
            print(f"state update failed: {exc}", file=sys.stderr)
            return 1
    else:
        print(f"resuming project {project_id}")
        try:
            _record(inputs, channel=channel_slug, project_id=project_id)
        except RuntimeError as exc:
            print(f"state update failed: {exc}", file=sys.stderr)
            return 1

    worker_id = f"gha-{inputs['request_id'][:8]}"
    try:
        leased = job_queue.lease(
            worker_id=worker_id, kinds=("telegram_production",), lease_seconds=3600
        )
        if leased is not None:
            job = leased
    except Exception as exc:  # noqa: BLE001 - lease is best effort
        print(f"lease warning: {exc}")

    orchestrator = Orchestrator(services)
    try:
        run = orchestrator.produce(
            scope,
            project_id,
            actor="telegram",
            narration=True,
            request_publication=True,
        )
        package_id = run.package_id
        package_status = run.package_status
        ok = bool(run.ok)
        result = _package_result(
            package_id, package_status, project_id, channel_slug, job.job_id
        )
        if package_id:
            try:
                _record(
                    inputs,
                    channel=channel_slug,
                    project_id=project_id,
                    package_id=package_id,
                    package_status=package_status,
                    stage="package",
                )
            except RuntimeError as exc:
                print(f"state update failed: {exc}", file=sys.stderr)
                return 1

        if ok and package_id and package_status in REVIEW_READY_STATUSES:
            try:
                job_queue.complete(job.job_id, worker_id, result=result)
            except Exception as exc:  # noqa: BLE001
                print(f"complete warning: {exc}")
            status, _ = _callback(
                inputs, "completed", "production complete", result
            )
            print(json.dumps(result, sort_keys=True))
            return 0 if 200 <= status < 300 else 1

        reason = (
            "production failed"
            if not ok
            else f"production finished without a review-ready package ({package_status})"
        )
        try:
            job_queue.fail(job.job_id, worker_id, reason)
        except Exception as exc:  # noqa: BLE001
            print(f"fail warning: {exc}")
        _callback(inputs, "failed", reason, result)
        return 1
    except Exception as exc:  # noqa: BLE001
        err = str(exc)[:500]
        print(f"production exception: {err}", file=sys.stderr)
        try:
            job_queue.fail(job.job_id, worker_id, err)
        except Exception:
            pass
        _callback(
            inputs,
            "failed",
            err,
            _package_result(None, None, project_id, channel_slug, job.job_id),
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
