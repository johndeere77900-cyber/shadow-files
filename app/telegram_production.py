"""Shadow Files Telegram production runner.

This module is invoked by the ``Shadow Files Telegram Production`` GitHub
Actions workflow (``.github/workflows/telegram_production.yml``). It is a
thin adapter over the existing ``shadow_platform`` production engine: it
validates the dispatched inputs, creates or retrieves a durable job record,
runs ``Orchestrator.produce()`` for a channel/project, and reports the
result to the Cloudflare integration through the authenticated callback
contract.

It never uploads to YouTube and never enables autonomous publishing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

from shadow_platform.channels import ChannelService
from shadow_platform.config import PlatformConfig
from shadow_platform.db import open_platform_database
from shadow_platform.jobs import JobQueue, QUEUED, RUNNING, SUCCEEDED, FAILED
from shadow_platform.manual_publishing import MANUAL_PUBLICATION_PENDING, TELEGRAM_DELIVERED
from shadow_platform.orchestrator import Orchestrator, PlatformServices
from shadow_platform.scoping import ChannelScope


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


def _resolve_channel(services: PlatformServices) -> ChannelScope:
    # Prefer the documented "shadow-files" channel; fall back to the first.
    channels = services.channels.list_channels(status="ACTIVE")
    target = None
    for ch in channels:
        if getattr(ch, "slug", None) == "shadow-files":
            target = ch
            break
    if target is None and channels:
        target = channels[0]
    if target is None:
        created = services.channels.seed_initial_channels()
        if created:
            target = created[0]
    if target is None:
        raise RuntimeError("No channel available for production")
    # seed if needed
    try:
        services.channels.seed_initial_channels()
    except Exception:
        pass
    return services.channels.scope(target.channel_id)


def _callback(
    inputs: dict[str, str],
    event: str,
    detail: str,
    result: dict[str, Any] | None = None,
    progress: dict[str, Any] | None = None,
) -> None:
    """Send one authenticated production callback event.

    Contract (agreed with the Cloudflare ``shadow-files`` Worker):
      POST /v1/production/callback
      event = "progress" | "completed" | "failed"
      HMAC-SHA256 over ``POST\n/v1/production/callback\n<ts>\n<sha256(body)>``
    """
    if event not in {"progress", "completed", "failed"}:
        raise ValueError(f"invalid callback event: {event}")
    callback_url = _env("CALLBACK_URL")
    callback_secret = _env("CALLBACK_SECRET")
    if not callback_url or not callback_secret:
        print("callback skipped: CALLBACK_URL/CALLBACK_SECRET not set")
        return
    base = callback_url.rstrip("/")
    pathname = "/v1/production/callback"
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
    data = json.dumps(body_obj, sort_keys=True).encode("utf-8")
    ts = str(int(time.time()))
    digest = hashlib.sha256(data).hexdigest()
    sig = hmac.new(callback_secret.encode("utf-8"), f"POST\n{pathname}\n{ts}\n{digest}".encode("utf-8"), hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        base + pathname,
        data=data,
        headers={
            "content-type": "application/json",
            "x-shadow-timestamp": ts,
            "x-shadow-signature": sig,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            print(f"callback {resp.status}: {resp.read().decode('utf-8', 'replace')[:300]}")
    except Exception as exc:  # noqa: BLE001
        print(f"callback failed: {exc}")


def main() -> int:
    try:
        inputs = _validate_inputs()
    except ValueError as exc:
        print(f"invalid inputs: {exc}", file=sys.stderr)
        return 2

    if inputs["operation"] == "status":
        print("status operation: no production run")
        _callback(inputs, "completed", "status check", {"verified": False})
        return 0

    # Build services.
    os.environ.setdefault("YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED", "false")
    config = PlatformConfig.from_env()
    services = PlatformServices.build(config)
    scope = _resolve_channel(services)
    channel = services.channels.get(scope.channel_id)
    channel_slug = channel.slug
    orchestrator = Orchestrator(services)

    # Durable job record (idempotent by request_id).
    job_queue = services.jobs
    job = job_queue.enqueue(
        kind="telegram_production",
        channel_id=scope.channel_id,
        payload={
            "request_id": inputs["request_id"],
            "conversation_id": inputs["conversation_id"],
            "message": inputs["message"],
        },
        idempotency_key=inputs["request_id"],
        max_attempts=2,
    )
    print(f"job {job.job_id} status={job.status}")

    if job.status in {SUCCEEDED}:
        print("job already succeeded; skipping")
        _callback(
            inputs,
            "completed",
            "already completed",
            {"job_id": job.job_id, "channel": channel_slug, "verified": True},
        )
        return 0

    # Create a content project for this request.
    project_id = services.strategy.create_project(
        scope,
        title=inputs["message"][:120],
        topic=inputs["message"],
        actor="telegram",
    )
    print(f"project {project_id}")

    # Mark job running.
    try:
        worker_id = f"gha-{inputs['request_id'][:8]}"
        leased = job_queue.lease(worker_id=worker_id, kinds=("telegram_production",), lease_seconds=3600)
        if leased is not None:
            job = leased
    except Exception as exc:  # noqa: BLE001
        print(f"lease warning: {exc}")

    _callback(
        inputs,
        "progress",
        "production started",
        {"job_id": job.job_id, "project_id": project_id, "channel": channel_slug},
        progress={"stage": "production", "percent": 10},
    )

    package_id = None
    package_status = None
    try:
        run = orchestrator.produce(
            scope,
            project_id,
            actor="telegram",
            narration=True,
            request_publication=True,
        )
        if run.package_id:
            package_id = run.package_id
        if run.package_status:
            package_status = run.package_status
        ok = bool(run.ok)
        # A review package is verified only when it was durably prepared.
        verified = bool(package_id)
        detail = "production complete" if ok else "production failed"
        result = {
            "job_id": job.job_id,
            "project_id": project_id,
            "package_id": package_id,
            "package_status": package_status,
            "channel": channel_slug,
            "verified": verified,
            "ok": ok,
        }
        if ok and verified:
            try:
                job_queue.complete(job.job_id, worker_id, result=result)
            except Exception as exc:  # noqa: BLE001
                print(f"complete warning: {exc}")
            _callback(inputs, "completed", detail, result)
            # A review package is ready; nothing has been published.
            print(json.dumps(result, sort_keys=True))
            return 0
        else:
            reason = detail if not ok else "production finished without a verified package"
            try:
                job_queue.fail(job.job_id, worker_id, reason)
            except Exception as exc:  # noqa: BLE001
                print(f"fail warning: {exc}")
            result["detail"] = reason
            _callback(inputs, "failed", reason, result)
            return 1
    except Exception as exc:  # noqa: BLE001
        err = str(exc)[:500]
        print(f"production exception: {err}", file=sys.stderr)
        try:
            job_queue.fail(job.job_id, worker_id, err)
        except Exception:
            pass
        _callback(inputs, "failed", err, {"job_id": job.job_id, "project_id": project_id, "channel": channel_slug, "verified": False})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
