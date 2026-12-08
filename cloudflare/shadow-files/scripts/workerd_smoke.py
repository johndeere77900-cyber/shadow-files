"""Local workerd smoke test for the Shadow Files publishing Worker.

This runs the real Worker inside workerd (via `wrangler dev --local`) with a
real (local) R2 binding, a real HMAC-authenticated client and a fake Telegram
Bot API server, then exercises package creation, uploads, signed links,
delivery, duplicate protection and channel isolation.

It never contacts Cloudflare or Telegram. Run it from the Worker directory:

    python3 scripts/workerd_smoke.py

Both `wrangler` and `workerd` must be installed (`npm install`).
"""

from __future__ import annotations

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

SECRET = "local-workerd-smoke-secret"
TOKEN = "999999:LOCAL-SMOKE-TOKEN"
CHAT_ID = "424242"
PORT = 8788
VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x07" * 4096
FOOTBALL_VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x09" * 2048
THUMBNAIL_BYTES = b"\x89PNG\r\n\x1a\n" + b"thumbnail" * 64


class FakeTelegram:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TelegramHandler)
        self.httpd.state = self
        self.port = self.httpd.server_address[1]
        self.next_message_id = 7000
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "FakeTelegram":
        self.thread.start()
        return self

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _TelegramHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_POST(self):  # noqa: N802 - http.server API
        state: FakeTelegram = self.server.state
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        method = self.path.rsplit("/", 1)[-1]
        fields: dict[str, str] = {}
        files: list[str] = []
        boundary = self.headers.get("Content-Type", "").split("boundary=", 1)[-1].encode()
        for chunk in body.split(b"--" + boundary):
            chunk = chunk.strip(b"\r\n")
            if not chunk or chunk.startswith(b"--"):
                continue
            head, _, data = chunk.partition(b"\r\n\r\n")
            headers = head.decode("utf-8", "replace")
            name = None
            for line in headers.splitlines():
                if 'name="' in line:
                    name = line.split('name="', 1)[1].split('"', 1)[0]
                if 'filename="' in line:
                    files.append(line.split('filename="', 1)[1].split('"', 1)[0])
            if name and not any("filename=" in line for line in headers.splitlines()):
                fields[name] = data.decode("utf-8", "replace")
        state.requests.append({"method": method, "fields": fields, "files": files})
        state.next_message_id += 1
        payload = json.dumps(
            {"ok": True, "result": {"message_id": state.next_message_id}}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def fake_package(
    *,
    channel_id: str,
    channel_slug: str,
    channel_name: str,
    package_id: str,
    title: str,
    category_id: str,
    video_bytes: int,
    thumbnail_bytes: int,
    video_sha256: str,
    thumbnail_sha256: str,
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
        description=f"{title} — local workerd smoke package.",
        hashtags=[f"#{channel_name.replace(' ', '')}"],
        tags=["smoke", "workerd"],
        category_id=category_id,
        category_name="Entertainment" if category_id == "24" else "Sports",
        playlist="Shadow Files — Investigations",
        recommended_publish_at=None,
        sources=[{"title": "Local smoke source", "publisher": "Shadow Files"}],
        disclosures=["Local workerd smoke test; nothing was published."],
        duration_seconds=12.5,
        resolution="1920x1080",
        video_bytes=video_bytes,
        thumbnail_bytes=thumbnail_bytes,
        video_sha256=video_sha256,
        thumbnail_sha256=thumbnail_sha256,
        telegram_text=lambda: (
            "SHADOW FILES — MANUAL PUBLISHING PACKAGE\n\n"
            f"{title}\n\nLocal workerd smoke test. This video has NOT been "
            "published to YouTube."
        ),
    )


def wait_for_health(client: CloudflarePublishingClient, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            client.health()
            return
        except CloudflareError as exc:  # Worker still booting
            last = exc
            time.sleep(1)
    raise SystemExit(f"Worker did not become healthy: {last}")


def main() -> int:
    checks: list[dict] = []
    telegram = FakeTelegram().start()
    dev_vars = WORKER_DIR / ".dev.vars"
    log_path = Path(tempfile.gettempdir()) / "shadow-files-wrangler.log"
    tmp = tempfile.mkdtemp(prefix="shadow-files-smoke-")
    root = Path(tmp)

    dev_vars.write_text(
        "\n".join(
            [
                f'SHADOW_WORKER_SECRET="{SECRET}"',
                f'TELEGRAM_TOKEN="{TOKEN}"',
                f'TELEGRAM_CHAT_ID="{CHAT_ID}"',
                f'TELEGRAM_API_BASE="http://127.0.0.1:{telegram.port}"',
            ]
        )
        + "\n"
    )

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

    try:
        wait_for_health(client)
        health = client.health()
        checks.append(
            {
                "check": "health",
                "ok": health.get("mode") == "manual"
                and health.get("bucket_bound")
                and not health.get("autonomous_publishing"),
                "detail": health,
            }
        )

        video = root / "northgate.mp4"
        video.write_bytes(VIDEO_BYTES)
        thumbnail = root / "northgate.png"
        thumbnail.write_bytes(THUMBNAIL_BYTES)

        import hashlib

        doc = fake_package(
            channel_id="channel-doc",
            channel_slug="shadow-files",
            channel_name="Shadow Files",
            package_id="11111111-1111-4111-8111-111111111111",
            title="The Northgate Signal",
            category_id="24",
            video_bytes=len(VIDEO_BYTES),
            thumbnail_bytes=len(THUMBNAIL_BYTES),
            video_sha256=hashlib.sha256(VIDEO_BYTES).hexdigest(),
            thumbnail_sha256=hashlib.sha256(THUMBNAIL_BYTES).hexdigest(),
        )
        stored = client.ensure_package(doc)
        checks.append(
            {"check": "package_create", "ok": stored.get("created") is True, "detail": stored}
        )

        client.upload_file(
            channel_slug="shadow-files",
            package_id=doc.package_id,
            kind="video",
            path=video,
            content_type="video/mp4",
        )
        client.upload_file(
            channel_slug="shadow-files",
            package_id=doc.package_id,
            kind="thumbnail",
            path=thumbnail,
            content_type="image/png",
        )
        uploaded = client.status(channel_slug="shadow-files", package_id=doc.package_id)
        checks.append(
            {
                "check": "uploads_stored",
                "ok": uploaded.parts == {}
                and "video" in uploaded.links
                and "thumbnail" in uploaded.links,
                "detail": {"links": sorted(uploaded.links)},
            }
        )

        delivered = client.deliver(channel_slug="shadow-files", package_id=doc.package_id)
        checks.append(
            {
                "check": "delivery_confirmed",
                "ok": delivered.status == "MANUAL_PUBLICATION_PENDING"
                and delivered.parts.get("video", {}).get("message_id") is not None
                and len(telegram.requests) == 4,
                "detail": {
                    "status": delivered.status,
                    "telegram_methods": [item["method"] for item in telegram.requests],
                    "video_message_id": delivered.parts.get("video", {}).get("message_id"),
                },
            }
        )

        # Signed link round trip: the exact uploaded bytes come back.
        link = delivered.links.get("video", "")
        with urllib.request.urlopen(link, timeout=30) as response:
            downloaded = response.read()
        checks.append(
            {
                "check": "signed_link_download",
                "ok": downloaded == VIDEO_BYTES,
                "detail": {"bytes": len(downloaded)},
            }
        )

        # Expired and tampered links are refused.
        expired = link.split("expires=", 1)[0] + "expires=1&sig=" + link.split("sig=", 1)[1]
        tampered = link.replace("sig=", "sig=deadbeef", 1)
        refusals = []
        for candidate in (expired, tampered):
            try:
                urllib.request.urlopen(candidate, timeout=15)
                refusals.append(200)
            except urllib.error.HTTPError as exc:
                refusals.append(exc.code)
        checks.append(
            {
                "check": "invalid_links_rejected",
                "ok": refusals == [403, 403],
                "detail": {"statuses": refusals},
            }
        )

        # A repeat delivery must not resend anything.
        before = len(telegram.requests)
        again = client.deliver(channel_slug="shadow-files", package_id=doc.package_id)
        checks.append(
            {
                "check": "duplicate_delivery_protected",
                "ok": again.duplicate and len(telegram.requests) == before,
                "detail": {"duplicate": again.duplicate, "sent": len(telegram.requests) - before},
            }
        )

        # Football channel: separate package, separate objects, no cross access.
        ball_video = root / "pressing.mp4"
        ball_video.write_bytes(FOOTBALL_VIDEO_BYTES)
        ball_thumb = root / "pressing.png"
        ball_thumb.write_bytes(THUMBNAIL_BYTES[:200])
        ball = fake_package(
            channel_id="channel-football",
            channel_slug="football",
            channel_name="Shadow Files Football",
            package_id="22222222-2222-4222-8222-222222222222",
            title="Pressing Traps Explained",
            category_id="17",
            video_bytes=len(FOOTBALL_VIDEO_BYTES),
            thumbnail_bytes=200,
            video_sha256=hashlib.sha256(FOOTBALL_VIDEO_BYTES).hexdigest(),
            thumbnail_sha256=hashlib.sha256(THUMBNAIL_BYTES[:200]).hexdigest(),
        )
        client.ensure_package(ball)
        client.upload_file(
            channel_slug="football",
            package_id=ball.package_id,
            kind="video",
            path=ball_video,
            content_type="video/mp4",
        )
        ball_delivered = client.deliver(channel_slug="football", package_id=ball.package_id)

        with urllib.request.urlopen(ball_delivered.links["video"], timeout=30) as response:
            ball_downloaded = response.read()

        cross_channel = "missing"
        try:
            client.status(channel_slug="shadow-files", package_id=ball.package_id)
            cross_channel = "accessible"
        except CloudflareError:
            cross_channel = "rejected"

        checks.append(
            {
                "check": "channel_isolation",
                "ok": cross_channel == "rejected"
                and ball_downloaded == FOOTBALL_VIDEO_BYTES
                and ball_delivered.status == "MANUAL_PUBLICATION_PENDING",
                "detail": {
                    "cross_channel": cross_channel,
                    "football_bytes": len(ball_downloaded),
                    "football_status": ball_delivered.status,
                },
            }
        )

        # Secrets never appear in a Worker response or in the Worker log.
        leak = TOKEN in json.dumps(stored) or TOKEN in json.dumps(
            {"status": delivered.status}
        )
        log_text = log_path.read_text(errors="replace") if log_path.exists() else ""
        checks.append(
            {
                "check": "no_secret_leak",
                "ok": not leak and TOKEN not in log_text and SECRET not in log_text,
                "detail": {"token_in_response": leak, "token_in_log": TOKEN in log_text},
            }
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
        log.close()
        telegram.close()
        if dev_vars.exists():
            dev_vars.unlink()
        shutil.rmtree(tmp, ignore_errors=True)

    for check in checks:
        print(json.dumps(check))
    failed = [check for check in checks if not check["ok"]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
