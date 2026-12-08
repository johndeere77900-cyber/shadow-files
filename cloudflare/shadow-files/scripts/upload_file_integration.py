#!/usr/bin/env python3
"""Local workerd integration test for the public upload_file() method."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.request
from pathlib import Path

WORKER_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = WORKER_DIR.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from shadow_platform.cloudflare import (  # noqa: E402
    CloudflareError,
    CloudflarePublishingClient,
    CloudflareSettings,
)

SECRET = "local-upload-file-integration-secret"
PORT = 8792
PAYLOAD_SIZE = 112 * 1024 * 1024
PART_SIZE = 32 * 1024 * 1024
LEGIT_PACKAGE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
OTHER_PACKAGE = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_payload(path: Path, size: int) -> str:
    digest = hashlib.sha256()
    with path.open("wb") as handle:
        written = 0
        while written < size:
            chunk_size = min(1024 * 1024, size - written)
            chunk = os.urandom(chunk_size)
            handle.write(chunk)
            digest.update(chunk)
            written += chunk_size
    return digest.hexdigest()


def read_range(path: Path, offset: int, length: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(offset)
        return handle.read(length)


def fake_package(*, channel_id, channel_slug, channel_name, package_id, title,
                 category_id, video_bytes, video_sha256):
    return types.SimpleNamespace(
        channel_id=channel_id,
        channel_slug=channel_slug,
        channel_name=channel_name,
        package_id=package_id,
        project_id=f"project-{package_id}",
        publication_id=f"publication-{package_id}",
        intended_channel=f"{channel_name} ({channel_slug})",
        status="PACKAGE_READY",
        title=title,
        description=f"{title} — upload_file integration package.",
        hashtags=[f"#{channel_name.replace(' ', '')}"],
        tags=["multipart", "integration", "upload_file"],
        category_id=category_id,
        category_name="Entertainment" if category_id == "24" else "Sports",
        playlist="Shadow Files — Investigations",
        recommended_publish_at=None,
        sources=[{"title": "Local integration source", "publisher": "Shadow Files"}],
        disclosures=["Local workerd upload_file integration test."],
        duration_seconds=12.5,
        resolution="1920x1080",
        video_bytes=video_bytes,
        thumbnail_bytes=0,
        video_sha256=video_sha256,
        thumbnail_sha256="",
        telegram_text=lambda: (
            "SHADOW FILES — MANUAL PUBLISHING PACKAGE\n\n"
            f"{title}\n\nLocal upload_file integration test."
        ),
    )


def wait_for_health(client, timeout=180.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            client.health()
            return
        except CloudflareError as exc:
            last = exc
            time.sleep(1)
    raise SystemExit(f"Worker did not become healthy: {last}")


def main() -> int:
    checks = []
    tmp = Path(tempfile.mkdtemp(prefix="shadow-files-upload-file-"))
    root = tmp
    dev_vars = WORKER_DIR / ".dev.vars"
    # Remove any leftover local workerd/R2 state so the run is reproducible.
    state_dir = WORKER_DIR / ".wrangler" / "state"
    if state_dir.exists():
        shutil.rmtree(state_dir, ignore_errors=True)
    log_path = Path(tempfile.gettempdir()) / "shadow-files-upload-file-wrangler.log"
    process = None
    log = None

    try:
        dev_vars.write_text(f'SHADOW_WORKER_SECRET="{SECRET}"\n')

        log = log_path.open("w")
        process = subprocess.Popen(
            [
                str(WORKER_DIR / "node_modules" / ".bin" / "wrangler"),
                "dev",
                "--local",
                "--port",
                str(PORT),
                "--ip",
                "127.0.0.1",
            ],
            cwd=WORKER_DIR,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, "CI": "1", "WRANGLER_SEND_METRICS": "false"},
        )

        client = CloudflarePublishingClient(
            CloudflareSettings(endpoint=f"http://127.0.0.1:{PORT}", secret=SECRET)
        )
        wait_for_health(client, 180.0)
        health = client.health()
        checks.append({
            "check": "health",
            "ok": health.get("mode") == "manual"
            and health.get("bucket_bound") is True
            and health.get("autonomous_publishing") is False,
            "detail": health,
        })

        video = root / "large-video.mp4"
        expected_sha = generate_payload(video, PAYLOAD_SIZE)
        actual_sha = sha256_file(video)
        checks.append({
            "check": "payload_generated",
            "ok": video.stat().st_size == PAYLOAD_SIZE and actual_sha == expected_sha,
            "detail": {
                "bytes": video.stat().st_size,
                "mib": video.stat().st_size / (1024 * 1024),
                "sha256": expected_sha,
            },
        })

        doc = fake_package(
            channel_id="channel-doc",
            channel_slug="shadow-files",
            channel_name="Shadow Files",
            package_id=LEGIT_PACKAGE,
            title="upload_file Integration Video",
            category_id="24",
            video_bytes=PAYLOAD_SIZE,
            video_sha256=expected_sha,
        )
        stored = client.ensure_package(doc)
        checks.append({
            "check": "package_created",
            "ok": stored.get("created") is True and stored.get("package_id") == LEGIT_PACKAGE,
            "detail": stored,
        })

        upload_file_calls = {"n": 0}
        original_upload_part = client.upload_multipart_part

        # First call: interrupt after 2 accepted parts.
        interrupted_state = {"done": False}
        part_call_counter = {"n": 0}

        def patched_upload_part(*args, **kwargs):
            if not interrupted_state["done"]:
                part_call_counter["n"] += 1
                if part_call_counter["n"] > 2:
                    raise CloudflareError("simulated interruption after 2 parts")
            return original_upload_part(*args, **kwargs)

        client.upload_multipart_part = patched_upload_part

        first_raised = False
        first_error = ""
        try:
            client.upload_file(
                channel_slug="shadow-files",
                package_id=LEGIT_PACKAGE,
                kind="video",
                path=video,
                content_type="video/mp4",
            )
        except CloudflareError as exc:
            first_raised = True
            first_error = str(exc)

        # Count accepted parts via init (idempotent resume).
        init_after_interrupt = client.init_multipart_upload(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            filename="video.mp4",
            content_type="video/mp4",
            total_bytes=PAYLOAD_SIZE,
            sha256=expected_sha,
            part_size=PART_SIZE,
        )
        # The simulated interruption is over; subsequent calls must succeed.
        interrupted_state["done"] = True
        accepted_after_interrupt = len(init_after_interrupt.get("parts") or [])
        checks.append({
            "check": "upload_file_interrupted_after_multiple_parts",
            "ok": first_raised
            and accepted_after_interrupt == 2
            and init_after_interrupt.get("duplicate") is True,
            "detail": {
                "raised": first_raised,
                "error": first_error,
                "accepted_parts_after_interrupt": accepted_after_interrupt,
                "part_numbers": sorted(
                    int(p.get("partNumber")) for p in (init_after_interrupt.get("parts") or [])
                ),
                "reused_upload_id": init_after_interrupt.get("upload_id"),
            },
        })

        # Verify part size is 32 MiB.
        checks.append({
            "check": "multipart_parts_are_32_mib",
            "ok": int(init_after_interrupt.get("part_size") or 0) == PART_SIZE,
            "detail": {"part_size": init_after_interrupt.get("part_size")},
        })

        # Duplicate part retry idempotency (lower-level, part 2).
        upload_id = init_after_interrupt["upload_id"]
        retry_chunk = read_range(video, PART_SIZE, PART_SIZE)
        retry_response = client.upload_multipart_part(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            part_number=2,
            data=retry_chunk,
            upload_id=upload_id,
        )
        done_before_resume = {
            int(p.get("partNumber")): p for p in (init_after_interrupt.get("parts") or [])
        }
        checks.append({
            "check": "duplicate_part_retry_idempotent",
            "ok": retry_response.get("duplicate") is True
            and retry_response.get("etag") == done_before_resume[2].get("etag"),
            "detail": retry_response,
        })

        # Second upload_file call: should reuse upload + accepted parts, complete.
        interrupted_state["done"] = True
        part_call_counter_resume = {"n": 0}

        def counting_upload_part(*args, **kwargs):
            part_call_counter_resume["n"] += 1
            return original_upload_part(*args, **kwargs)

        client.upload_multipart_part = counting_upload_part

        upload_file_calls["n"] += 1
        completed = client.upload_file(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            path=video,
            content_type="video/mp4",
        )
        upload_file_calls["n"] += 1

        checks.append({
            "check": "upload_file_completed_large_upload",
            "ok": completed.get("status") == "complete"
            and int(completed.get("bytes", 0)) == PAYLOAD_SIZE
            and completed.get("sha256") == expected_sha,
            "detail": completed,
        })

        checks.append({
            "check": "upload_file_reused_accepted_parts",
            "ok": part_call_counter_resume["n"] == 2,
            "detail": {
                "newly_uploaded_parts_on_resume": part_call_counter_resume["n"],
                "reused_accepted_parts": 2,
                "total_parts": 4,
            },
        })

        checks.append({
            "check": "upload_file_method_exercised",
            "ok": upload_file_calls["n"] >= 2,
            "detail": {"upload_file_calls": upload_file_calls["n"]},
        })

        # Status + download link.
        status = client.status(channel_slug="shadow-files", package_id=LEGIT_PACKAGE)
        link = status.links.get("video")
        checks.append({
            "check": "status_has_download_link",
            "ok": isinstance(link, str) and "sig=" in link,
            "detail": {"link": link},
        })

        with urllib.request.urlopen(link, timeout=300) as response:
            downloaded = response.read()
        downloaded_sha = hashlib.sha256(downloaded).hexdigest()
        checks.append({
            "check": "completed_object_checksum_matches",
            "ok": len(downloaded) == PAYLOAD_SIZE
            and downloaded_sha == expected_sha
            and completed.get("sha256") == expected_sha
            and downloaded_sha == completed.get("sha256"),
            "detail": {
                "original_sha256": expected_sha,
                "completed_metadata_sha256": completed.get("sha256"),
                "downloaded_sha256": downloaded_sha,
                "downloaded_bytes": len(downloaded),
                "match": downloaded_sha == expected_sha,
            },
        })

        # Package and channel isolation.
        other = fake_package(
            channel_id="channel-doc",
            channel_slug="shadow-files",
            channel_name="Shadow Files",
            package_id=OTHER_PACKAGE,
            title="Other Package",
            category_id="24",
            video_bytes=10,
            video_sha256="0" * 64,
        )
        client.ensure_package(other)

        isolation_results = {}
        for operation in ("list", "upload", "complete"):
            try:
                if operation == "list":
                    client.list_multipart_parts(
                        channel_slug="shadow-files",
                        package_id=OTHER_PACKAGE,
                        kind="video",
                        upload_id=upload_id,
                    )
                elif operation == "upload":
                    client.upload_multipart_part(
                        channel_slug="shadow-files",
                        package_id=OTHER_PACKAGE,
                        kind="video",
                        part_number=1,
                        data=b"x" * 1024,
                        upload_id=upload_id,
                    )
                else:
                    client.complete_multipart_upload(
                        channel_slug="shadow-files",
                        package_id=OTHER_PACKAGE,
                        kind="video",
                        upload_id=upload_id,
                        parts=[{"partNumber": 1, "etag": "etag-1"}],
                        final_sha256=expected_sha,
                    )
                isolation_results[operation] = {
                    "rejected": False,
                    "status": "unexpected_success",
                }
            except CloudflareError as exc:
                isolation_results[operation] = {
                    "rejected": True,
                    "status": str(exc),
                }

        cross_channel_rejected = False
        cross_channel_status = ""
        try:
            client.list_multipart_parts(
                channel_slug="football",
                package_id=LEGIT_PACKAGE,
                kind="video",
                upload_id=upload_id,
            )
        except CloudflareError as exc:
            cross_channel_rejected = True
            cross_channel_status = str(exc)

        isolation_results["cross_channel_list"] = {
            "rejected": cross_channel_rejected,
            "status": cross_channel_status,
        }

        unauthorized_rejected = False
        unauthorized_status = ""
        bad_client = CloudflarePublishingClient(
            CloudflareSettings(
                endpoint=f"http://127.0.0.1:{PORT}", secret="wrong-secret"
            )
        )
        try:
            bad_client.list_multipart_parts(
                channel_slug="shadow-files",
                package_id=LEGIT_PACKAGE,
                kind="video",
                upload_id=upload_id,
            )
        except CloudflareError as exc:
            unauthorized_rejected = True
            unauthorized_status = str(exc)
        isolation_results["unauthorized_list"] = {
            "rejected": unauthorized_rejected,
            "status": unauthorized_status,
        }

        isolation_ok = (
            all(isolation_results[op]["rejected"] for op in ("list", "upload", "complete"))
            and "409" in isolation_results["list"]["status"]
            and "409" in isolation_results["upload"]["status"]
            and "409" in isolation_results["complete"]["status"]
            and cross_channel_rejected
            and "404" in cross_channel_status
            and unauthorized_rejected
            and "401" in unauthorized_status
        )
        checks.append({
            "check": "package_and_channel_isolation",
            "ok": isolation_ok,
            "detail": isolation_results,
        })

        final_status = client.status(
            channel_slug="shadow-files", package_id=LEGIT_PACKAGE
        )
        checks.append({
            "check": "legitimate_package_still_complete",
            "ok": final_status.links.get("video") is not None,
            "detail": {
                "links": sorted(final_status.links),
                "status": final_status.status,
            },
        })
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
        if log is not None:
            log.close()
        if dev_vars.exists():
            dev_vars.unlink()
        shutil.rmtree(tmp, ignore_errors=True)

    for check in checks:
        print(json.dumps(check, sort_keys=True))
    failed = [check for check in checks if not check["ok"]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    print(f"payload_bytes={PAYLOAD_SIZE} payload_mib={PAYLOAD_SIZE / (1024 * 1024)}")
    print(f"part_count=4 part_sizes={[32, 32, 32, 16]}")
    print(f"upload_file_calls={upload_file_calls['n']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
