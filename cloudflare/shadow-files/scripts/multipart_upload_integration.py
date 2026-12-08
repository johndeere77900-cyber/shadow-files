#!/usr/bin/env python3
"""Local workerd integration test for large-file multipart uploads.

This runs the real Shadow Files Worker inside workerd (via ``wrangler dev
--local``) with a real local R2 binding and exercises the Python
``CloudflarePublishingClient`` multipart API end to end:

* generate a video-like payload larger than 100 MiB;
* initiate a multipart upload through the Worker;
* upload several 32 MiB parts through the Python client;
* interrupt after multiple parts are accepted;
* resume using the same upload id and reuse the accepted parts;
* retry an already accepted part and verify idempotency;
* complete using server-recorded part metadata;
* retrieve the completed object and independently verify SHA-256;
* verify package and channel isolation.

No Cloudflare, Telegram or production R2 resource is touched.
"""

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
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORKER_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = WORKER_DIR.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from shadow_platform.cloudflare import (  # noqa: E402
    CloudflareError,
    CloudflarePublishingClient,
    CloudflareSettings,
)

SECRET = "local-multipart-integration-secret"
PORT = 8791
PAYLOAD_SIZE = 112 * 1024 * 1024
PART_SIZE = 32 * 1024 * 1024
LEGIT_PACKAGE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_PACKAGE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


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


def fake_package(
    *,
    channel_id: str,
    channel_slug: str,
    channel_name: str,
    package_id: str,
    title: str,
    category_id: str,
    video_bytes: int,
    video_sha256: str,
) -> types.SimpleNamespace:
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
        description=f"{title} — multipart integration package.",
        hashtags=[f"#{channel_name.replace(' ', '')}"],
        tags=["multipart", "integration"],
        category_id=category_id,
        category_name="Entertainment" if category_id == "24" else "Sports",
        playlist="Shadow Files — Investigations",
        recommended_publish_at=None,
        sources=[{"title": "Local integration source", "publisher": "Shadow Files"}],
        disclosures=["Local workerd multipart integration test."],
        duration_seconds=12.5,
        resolution="1920x1080",
        video_bytes=video_bytes,
        thumbnail_bytes=0,
        video_sha256=video_sha256,
        thumbnail_sha256="",
        telegram_text=lambda: (
            "SHADOW FILES — MANUAL PUBLISHING PACKAGE\n\n"
            f"{title}\n\nLocal multipart integration test."
        ),
    )


def wait_for_health(client: CloudflarePublishingClient, timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            client.health()
            return
        except CloudflareError as exc:
            last = exc
            time.sleep(1)
    raise SystemExit(f"Worker did not become healthy: {last}")


def main() -> int:
    checks: list[dict] = []
    tmp = Path(tempfile.mkdtemp(prefix="shadow-files-multipart-"))
    root = tmp
    dev_vars = WORKER_DIR / ".dev.vars"
    log_path = Path(tempfile.gettempdir()) / "shadow-files-multipart-wrangler.log"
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
        checks.append(
            {
                "check": "health",
                "ok": health.get("mode") == "manual"
                and health.get("bucket_bound") is True
                and health.get("autonomous_publishing") is False,
                "detail": health,
            }
        )

        video = root / "large-video.mp4"
        expected_sha = generate_payload(video, PAYLOAD_SIZE)
        actual_sha = sha256_file(video)
        checks.append(
            {
                "check": "payload_generated",
                "ok": video.stat().st_size == PAYLOAD_SIZE and actual_sha == expected_sha,
                "detail": {
                    "bytes": video.stat().st_size,
                    "mib": video.stat().st_size / (1024 * 1024),
                    "sha256": expected_sha,
                },
            }
        )

        doc = fake_package(
            channel_id="channel-doc",
            channel_slug="shadow-files",
            channel_name="Shadow Files",
            package_id=LEGIT_PACKAGE,
            title="Multipart Integration Video",
            category_id="24",
            video_bytes=PAYLOAD_SIZE,
            video_sha256=expected_sha,
        )
        stored = client.ensure_package(doc)
        checks.append(
            {
                "check": "package_created",
                "ok": stored.get("created") is True and stored.get("package_id") == LEGIT_PACKAGE,
                "detail": stored,
            }
        )

        # 1. Initiate multipart upload through the real Worker.
        init = client.init_multipart_upload(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            filename="video.mp4",
            content_type="video/mp4",
            total_bytes=PAYLOAD_SIZE,
            sha256=expected_sha,
            part_size=PART_SIZE,
        )
        upload_id = init["upload_id"]
        init_part_size = int(init.get("part_size") or PART_SIZE)
        checks.append(
            {
                "check": "multipart_initiated",
                "ok": init.get("created") is True and bool(upload_id),
                "detail": {
                    "upload_id": upload_id,
                    "part_size": init_part_size,
                    "parts_already_present": len(init.get("parts") or []),
                },
            }
        )

        # 2. Upload the first two 32 MiB parts, then intentionally interrupt.
        parts_meta: list[dict] = []
        part_number = 1
        offset = 0
        interrupt_after = 2
        uploaded_before_interrupt = 0
        while offset < PAYLOAD_SIZE and part_number <= interrupt_after:
            chunk_len = min(init_part_size, PAYLOAD_SIZE - offset)
            chunk = read_range(video, offset, chunk_len)
            response = client.upload_multipart_part(
                channel_slug="shadow-files",
                package_id=LEGIT_PACKAGE,
                kind="video",
                part_number=part_number,
                data=chunk,
                upload_id=upload_id,
            )
            parts_meta.append({"partNumber": part_number, "etag": response["etag"]})
            uploaded_before_interrupt += 1
            offset += len(chunk)
            part_number += 1

        checks.append(
            {
                "check": "interrupted_after_multiple_parts",
                "ok": uploaded_before_interrupt == interrupt_after,
                "detail": {
                    "parts_uploaded_before_interrupt": uploaded_before_interrupt,
                    "bytes_uploaded_before_interrupt": offset,
                },
            }
        )

        # 3. Resume: discover previously accepted parts and reuse them.
        listed = client.list_multipart_parts(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            upload_id=upload_id,
        )
        done = {int(p.get("partNumber")): p for p in (listed.get("parts") or [])}
        checks.append(
            {
                "check": "resume_discovered_accepted_parts",
                "ok": len(done) == interrupt_after,
                "detail": {
                    "listed_parts": len(done),
                    "part_numbers": sorted(done),
                },
            }
        )

        # Retry part 2 with identical bytes and verify idempotency.
        retry_chunk = read_range(video, PART_SIZE, PART_SIZE)
        retry_response = client.upload_multipart_part(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            part_number=2,
            data=retry_chunk,
            upload_id=upload_id,
        )
        checks.append(
            {
                "check": "duplicate_part_retry_idempotent",
                "ok": retry_response.get("duplicate") is True
                and retry_response.get("etag") == done[2].get("etag"),
                "detail": retry_response,
            }
        )

        # Upload the remaining parts, reusing accepted ones.
        parts_meta = []
        part_number = 1
        offset = 0
        reused = 0
        uploaded_now = 0
        while offset < PAYLOAD_SIZE:
            chunk_len = min(init_part_size, PAYLOAD_SIZE - offset)
            if part_number in done:
                parts_meta.append(
                    {"partNumber": part_number, "etag": done[part_number]["etag"]}
                )
                reused += 1
            else:
                chunk = read_range(video, offset, chunk_len)
                response = client.upload_multipart_part(
                    channel_slug="shadow-files",
                    package_id=LEGIT_PACKAGE,
                    kind="video",
                    part_number=part_number,
                    data=chunk,
                    upload_id=upload_id,
                )
                parts_meta.append({"partNumber": part_number, "etag": response["etag"]})
                uploaded_now += 1
            offset += chunk_len
            part_number += 1

        checks.append(
            {
                "check": "resume_completed_remaining_parts",
                "ok": reused == interrupt_after and uploaded_now == 2,
                "detail": {
                    "reused_parts": reused,
                    "newly_uploaded_parts": uploaded_now,
                    "total_parts": len(parts_meta),
                },
            }
        )

        # 4. Complete using server-recorded part metadata.
        completed = client.complete_multipart_upload(
            channel_slug="shadow-files",
            package_id=LEGIT_PACKAGE,
            kind="video",
            upload_id=upload_id,
            parts=parts_meta,
            final_sha256=expected_sha,
        )
        checks.append(
            {
                "check": "multipart_completed",
                "ok": completed.get("status") == "complete"
                and int(completed.get("bytes", 0)) == PAYLOAD_SIZE
                and completed.get("sha256") == expected_sha,
                "detail": completed,
            }
        )

        # 5. Retrieve and independently verify SHA-256.
        status = client.status(channel_slug="shadow-files", package_id=LEGIT_PACKAGE)
        link = status.links.get("video")
        checks.append(
            {
                "check": "status_has_download_link",
                "ok": isinstance(link, str) and "sig=" in link,
                "detail": {"link": link},
            }
        )
        with urllib.request.urlopen(link, timeout=300) as response:
            downloaded = response.read()
        downloaded_sha = hashlib.sha256(downloaded).hexdigest()
        checks.append(
            {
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
            }
        )

        # 6. Package and channel isolation.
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
        # Different package in the same channel cannot list/resume/complete.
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
                        parts=parts_meta,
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

        # Different channel cannot access the legitimate package/upload.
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

        # Unauthorized (wrong secret) operation is rejected.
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
            all(
                isolation_results[op]["rejected"]
                for op in ("list", "upload", "complete")
            )
            and isolation_results["list"]["status"].find("409") >= 0
            and isolation_results["upload"]["status"].find("409") >= 0
            and isolation_results["complete"]["status"].find("409") >= 0
            and cross_channel_rejected
            and "404" in cross_channel_status
            and unauthorized_rejected
            and "401" in unauthorized_status
        )
        checks.append(
            {
                "check": "package_and_channel_isolation",
                "ok": isolation_ok,
                "detail": isolation_results,
            }
        )

        # Legitimate package remains complete and retrievable after isolation attempts.
        final_status = client.status(
            channel_slug="shadow-files", package_id=LEGIT_PACKAGE
        )
        checks.append(
            {
                "check": "legitimate_package_still_complete",
                "ok": final_status.links.get("video") is not None,
                "detail": {
                    "links": sorted(final_status.links),
                    "status": final_status.status,
                },
            }
        )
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
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
