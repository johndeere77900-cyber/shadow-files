"""Cloudflare Worker handoff for manual publishing packages.

A local HTTP server implements the Worker contract (HMAC-authenticated
package creation, checksum-verified uploads, idempotent delivery) so the
Python client and the lifecycle mapping are exercised over real HTTP without
touching Cloudflare or Telegram. The Worker's own behaviour is covered by
``cloudflare/shadow-files/test/worker.test.mjs`` against the same contract.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from shadow_platform.cloudflare import (
    CloudflareError,
    CloudflarePublishingClient,
    CloudflareSettings,
)
from shadow_platform.config import PlatformConfig
from shadow_platform.db import iso, utcnow
from shadow_platform.manual_publishing import (
    MANUAL_PUBLICATION_PENDING,
    MANUALLY_PUBLISHED,
    TELEGRAM_DELIVERY_FAILED,
    TELEGRAM_DELIVERED,
)
from shadow_platform.orchestrator import PlatformServices

from tests.test_platform_manual_publishing import THUMBNAIL_BYTES, VIDEO_BYTES

SECRET = "unit-test-worker-secret"
TELEGRAM_TOKEN = "123456:WORKER-TOKEN-MUST-NOT-LEAK"


class FakeWorkerServer:
    """Minimal implementation of the Worker HTTP contract."""

    def __init__(self, *, secret: str = SECRET) -> None:
        self.secret = secret
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _WorkerHandler)
        self.httpd.state = self
        self.port = self.httpd.server_address[1]
        self.packages: dict[tuple[str, str], dict] = {}
        self.uploads: list[dict] = []
        self.deliveries: list[dict] = []
        self.fail_next_delivery = False
        self.next_message_id = 5000
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "FakeWorkerServer":
        self.thread.start()
        return self

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- helpers ------------------------------------------------------

    def object_keys(self) -> list[str]:
        keys = []
        for (channel, package_id), metadata in self.packages.items():
            keys.append(f"packages/{channel}/{package_id}/metadata.json")
            for kind, filename in metadata.get("filenames", {}).items():
                keys.append(f"packages/{channel}/{package_id}/{kind}/{filename}")
        return sorted(keys)

    def upload_count(self, kind: str) -> int:
        return len([item for item in self.uploads if item["kind"] == kind])

    def verify(self, method: str, path: str, timestamp: str, body: bytes, signature: str) -> bool:
        canonical = "\n".join(
            [method, path, timestamp, hashlib.sha256(body).hexdigest()]
        )
        expected = hmac.new(
            self.secret.encode(), canonical.encode(), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, signature)


class _WorkerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence the test server
        return

    # -- helpers ------------------------------------------------------

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self, body: bytes) -> bool:
        state: FakeWorkerServer = self.server.state
        timestamp = self.headers.get("x-shadow-timestamp", "")
        signature = self.headers.get("x-shadow-signature", "")
        pathname = self.path.split("?", 1)[0]
        if not timestamp or not signature:
            self._send(401, {"ok": False, "error": "missing_signature"})
            return False
        if not state.verify(self.command, pathname, timestamp, body, signature):
            self._send(401, {"ok": False, "error": "invalid_signature"})
            return False
        return True

    # -- routes -------------------------------------------------------

    def do_GET(self):  # noqa: N802 - http.server API
        state: FakeWorkerServer = self.server.state
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/health":
            self._send(
                200,
                {
                    "ok": True,
                    "service": "shadow-files-publishing",
                    "mode": "manual",
                    "autonomous_publishing": False,
                    "bucket_bound": True,
                    "telegram_configured": True,
                },
            )
            return

        if not self._authorized(b""):
            return

        query = urllib.parse.parse_qs(url.query)
        channel = (query.get("channel") or [""])[0]
        package_id = (query.get("package_id") or [""])[0]
        package = state.packages.get((channel, package_id))
        if package is None:
            self._send(404, {"ok": False, "error": "package_not_found"})
            return
        self._send(
            200,
            {
                "ok": True,
                "channel": channel,
                "package_id": package_id,
                "status": package["delivery"]["status"],
                "attempts": package["delivery"]["attempts"],
                "parts": package["delivery"]["parts"],
                "files": package.get("files", {}),
                "links": package.get("links", {}),
            },
        )

    def do_POST(self):  # noqa: N802 - http.server API
        state: FakeWorkerServer = self.server.state
        body = self._read_body()
        url = urllib.parse.urlsplit(self.path)
        if not self._authorized(body):
            return

        if url.path == "/v1/packages":
            payload = json.loads(body.decode())
            channel = payload["channel"]["slug"]
            package_id = payload["package"]["package_id"]
            existing = state.packages.get((channel, package_id))
            state.packages[(channel, package_id)] = {
                "payload": payload,
                "delivery": existing["delivery"]
                if existing
                else {"status": "PACKAGE_READY", "attempts": 0, "parts": {}},
                "files": existing.get("files", {}) if existing else {},
                "filenames": existing.get("filenames", {}) if existing else {},
                "links": existing.get("links", {}) if existing else {},
            }
            self._send(
                200 if existing else 201,
                {
                    "ok": True,
                    "created": existing is None,
                    "duplicate": existing is not None,
                    "package_id": package_id,
                    "channel": channel,
                    "status": state.packages[(channel, package_id)]["delivery"]["status"],
                    "files": state.packages[(channel, package_id)]["files"],
                },
            )
            return

        match = re.match(r"^/v1/packages/([^/]+)/deliver$", url.path)
        if match:
            query = urllib.parse.parse_qs(url.query)
            channel = (query.get("channel") or [""])[0]
            package_id = match.group(1)
            package = state.packages.get((channel, package_id))
            if package is None:
                self._send(404, {"ok": False, "error": "package_not_found"})
                return
            if "video" not in package["files"]:
                self._send(409, {"ok": False, "error": "video_not_uploaded"})
                return

            delivery = package["delivery"]
            force = bool(json.loads(body.decode()).get("force")) if body else False
            if not force and delivery["status"] in {
                TELEGRAM_DELIVERED,
                MANUAL_PUBLICATION_PENDING,
            }:
                self._send(
                    200,
                    {
                        "ok": True,
                        "duplicate": True,
                        "channel": channel,
                        "package_id": package_id,
                        "status": delivery["status"],
                        "parts": delivery["parts"],
                        "links": package.get("links", {}),
                    },
                )
                return

            state.deliveries.append({"channel": channel, "package_id": package_id})
            delivery["attempts"] += 1

            if state.fail_next_delivery:
                state.fail_next_delivery = False
                delivery["status"] = TELEGRAM_DELIVERY_FAILED
                delivery["error"] = "telegram_refused"
                if "video" not in delivery["parts"]:
                    state.next_message_id += 1
                    delivery["parts"]["video"] = {"message_id": state.next_message_id}
                self._send(
                    502,
                    {
                        "ok": False,
                        "error": "telegram_refused",
                        "channel": channel,
                        "package_id": package_id,
                        "status": delivery["status"],
                        "attempts": delivery["attempts"],
                        "parts": delivery["parts"],
                    },
                )
                return

            state.next_message_id += 1
            video_id = delivery["parts"].setdefault(
                "video", {"message_id": state.next_message_id, "method": "document"}
            )
            state.next_message_id += 1
            delivery["parts"].setdefault(
                "thumbnail_photo", {"message_id": state.next_message_id}
            )
            state.next_message_id += 1
            delivery["parts"].setdefault(
                "thumbnail_document", {"message_id": state.next_message_id}
            )
            if "metadata" not in delivery["parts"]:
                state.next_message_id += 1
                delivery["parts"]["metadata"] = {
                    "message_ids": [state.next_message_id]
                }
            delivery["status"] = MANUAL_PUBLICATION_PENDING
            delivery["error"] = None
            links = {
                kind: f"{state.url}/v1/packages/{package_id}/files/{kind}"
                f"?channel={channel}&expires=9999999999&sig={kind}-signature"
                for kind in ("video", "thumbnail")
                if kind in package["files"]
            }
            package["links"] = links
            self._send(
                200,
                {
                    "ok": True,
                    "channel": channel,
                    "package_id": package_id,
                    "status": delivery["status"],
                    "attempts": delivery["attempts"],
                    "parts": delivery["parts"],
                    "links": links,
                    "published_to_youtube": False,
                },
            )
            return

        self._send(404, {"ok": False, "error": "not_found"})

    def do_PUT(self):  # noqa: N802 - http.server API
        state: FakeWorkerServer = self.server.state
        body = self._read_body()
        url = urllib.parse.urlsplit(self.path)
        if not self._authorized(body):
            return

        match = re.match(r"^/v1/packages/([^/]+)/files/(video|thumbnail)$", url.path)
        if not match:
            self._send(404, {"ok": False, "error": "not_found"})
            return
        package_id, kind = match.group(1), match.group(2)
        query = urllib.parse.parse_qs(url.query)
        channel = (query.get("channel") or [""])[0]
        filename = (query.get("filename") or [""])[0]
        package = state.packages.get((channel, package_id))
        if package is None:
            self._send(404, {"ok": False, "error": "package_not_found"})
            return

        digest = hashlib.sha256(body).hexdigest()
        if self.headers.get("x-shadow-sha256") != digest:
            self._send(422, {"ok": False, "error": "checksum_mismatch"})
            return

        state.uploads.append(
            {"channel": channel, "package_id": package_id, "kind": kind, "bytes": body}
        )
        package["files"][kind] = {"bytes": len(body), "sha256": digest, "filename": filename}
        package["filenames"][kind] = filename
        self._send(
            200,
            {
                "ok": True,
                "channel": channel,
                "package_id": package_id,
                "kind": kind,
                "filename": filename,
                "bytes": len(body),
                "sha256": digest,
            },
        )


class CloudflareClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.worker = FakeWorkerServer().start()
        self.settings = CloudflareSettings(
            endpoint=self.worker.url, secret=SECRET, link_ttl_seconds=3600
        )
        self.client = CloudflarePublishingClient(self.settings)

    def tearDown(self) -> None:
        self.worker.close()

    def test_health_reports_manual_mode(self) -> None:
        health = self.client.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["mode"], "manual")
        self.assertFalse(health["autonomous_publishing"])

    def test_wrong_secret_is_rejected_without_leaking_it(self) -> None:
        bad = CloudflarePublishingClient(
            CloudflareSettings(endpoint=self.worker.url, secret="wrong-secret")
        )
        with self.assertRaises(CloudflareError) as caught:
            bad.status(channel_slug="shadow-files", package_id="any-package-id")
        self.assertNotIn("wrong-secret", str(caught.exception))
        self.assertIn("401", str(caught.exception))

    def test_unknown_channel_package_lookup_is_a_404(self) -> None:
        with self.assertRaises(CloudflareError) as caught:
            self.client.status(
                channel_slug="shadow-files", package_id="missing-package"
            )
        self.assertIn("404", str(caught.exception))

    def test_unreachable_worker_reports_a_clear_blocker(self) -> None:
        dead = CloudflarePublishingClient(
            CloudflareSettings(endpoint="http://127.0.0.1:1", secret=SECRET)
        )
        with self.assertRaises(CloudflareError) as caught:
            dead.health()
        message = str(caught.exception)
        self.assertIn("unreachable", message)
        self.assertNotIn(SECRET, message)


class CloudflareDeliveryTests(unittest.TestCase):
    """Package lifecycle driven through the Worker instead of direct Telegram."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.worker = FakeWorkerServer().start()
        self.config = self._config()
        self.services = PlatformServices.build(self.config)
        self.channels = self.services.channels
        self.channels.seed_initial_channels()
        self.documentary = self.channels.get_by_slug("shadow-files")
        self.football = self.channels.get_by_slug("football")
        self.doc_scope = self.channels.scope(self.documentary.channel_id)
        self.football_scope = self.channels.scope(self.football.channel_id)
        self.video = self.root / "renders" / "video.mp4"
        self.video.parent.mkdir(parents=True, exist_ok=True)
        self.video.write_bytes(VIDEO_BYTES)
        self.thumbnail = self.root / "renders" / "thumbnail.png"
        self.thumbnail.write_bytes(THUMBNAIL_BYTES)

    def tearDown(self) -> None:
        self.services.connection.close()
        self.worker.close()
        self._tmp.cleanup()

    # -- fixtures -----------------------------------------------------

    def _config(self, **overrides) -> PlatformConfig:
        values = dict(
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
            autonomous_publishing_enabled=False,
            cloudflare_publishing_url=self.worker.url,
            cloudflare_publishing_secret=SECRET,
            cloudflare_link_ttl_seconds=3600,
        )
        values.update(overrides)
        return PlatformConfig(**values)

    def _render_file(self, scope, project_id: str) -> str:
        render_id = f"render-{project_id[-8:]}"
        self.services.connection.execute(
            """
            INSERT INTO renders (
                render_id, channel_id, project_id, path, status,
                duration_seconds, width, height, has_audio, quality_report,
                created_at
            ) VALUES (?, ?, ?, ?, 'COMPLETE', ?, ?, ?, ?, ?, ?)
            """,
            (
                render_id,
                scope.channel_id,
                project_id,
                str(self.video),
                59.8,
                1920,
                1080,
                1,
                json.dumps({"overall": "PASS"}),
                iso(utcnow()),
            ),
        )
        self.services.connection.commit()
        return render_id

    def _publication(self, scope, *, title: str = "Northgate Signal Station"):
        project_id = self.services.strategy.create_project(
            scope, title=title, topic=title
        )
        render_id = self._render_file(scope, project_id)
        return self.services.publications.request(
            scope,
            project_id=project_id,
            render_id=render_id,
            title=title,
            description="A neutral description of the recording.",
            tags=["documentary", "signal station"],
            thumbnail_path=str(self.thumbnail),
        )

    # -- helpers ------------------------------------------------------

    def _deliver(self, scope, publication, *, force: bool = False):
        package = self.services.packages.prepare(scope, publication.publication_id)
        return self.services.packages.deliver(
            scope, package.package_id, force=force
        )

    # -- tests --------------------------------------------------------

    def test_delivery_goes_through_the_worker_and_confirms_the_package(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self._deliver(self.doc_scope, publication)

        self.assertEqual(package.status, MANUAL_PUBLICATION_PENDING)
        self.assertEqual(package.delivery_method, "document")
        self.assertIsNotNone(package.video_message_id)
        self.assertIsNotNone(package.thumbnail_photo_message_id)
        self.assertIsNotNone(package.thumbnail_document_message_id)
        self.assertTrue(package.text_message_ids)
        self.assertTrue(package.delivery_links)
        self.assertTrue(any("sig=" in link for link in package.delivery_links))
        self.assertIsNotNone(package.delivered_at)

        # The Worker received the real files byte for byte.
        self.assertEqual(self.worker.upload_count("video"), 1)
        self.assertEqual(self.worker.upload_count("thumbnail"), 1)
        video_upload = self.worker.uploads[0]
        self.assertEqual(video_upload["bytes"], VIDEO_BYTES)
        thumbnail_upload = self.worker.uploads[1]
        self.assertEqual(thumbnail_upload["bytes"], THUMBNAIL_BYTES)

        (channel, package_id), stored = next(iter(self.worker.packages.items()))
        self.assertEqual(channel, "shadow-files")
        self.assertEqual(package_id, package.package_id)
        self.assertEqual(stored["payload"]["channel"]["name"], self.documentary.name)
        self.assertEqual(
            stored["payload"]["package"]["channel_slug"], "shadow-files"
        )
        self.assertIn("MANUAL PUBLISHING PACKAGE", stored["payload"]["telegram_text"])

        # Manual mode: the YouTube publication was never touched.
        row = self.services.connection.execute(
            "SELECT status, youtube_video_id, published_at FROM publications "
            "WHERE publication_id = ?",
            (publication.publication_id,),
        ).fetchone()
        self.assertEqual(row["status"], "AWAITING_APPROVAL")
        self.assertIsNone(row["youtube_video_id"])
        self.assertIsNone(row["published_at"])

    def test_retry_does_not_reupload_or_redeliver_confirmed_parts(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self._deliver(self.doc_scope, publication)
        self.assertEqual(package.status, MANUAL_PUBLICATION_PENDING)

        again = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(again.status, MANUAL_PUBLICATION_PENDING)
        self.assertEqual(len(self.worker.deliveries), 1)
        self.assertEqual(self.worker.upload_count("video"), 1)

        forced = self.services.packages.deliver(
            self.doc_scope, package.package_id, force=True
        )
        self.assertEqual(forced.status, MANUAL_PUBLICATION_PENDING)
        self.assertEqual(len(self.worker.deliveries), 2)
        # The video digest is unchanged, so it is not uploaded again.
        self.assertEqual(self.worker.upload_count("video"), 1)

    def test_worker_delivery_failure_is_retryable_and_keeps_confirmed_parts(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )

        self.worker.fail_next_delivery = True
        failed = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(failed.status, TELEGRAM_DELIVERY_FAILED)
        self.assertIn("telegram_refused", failed.error or "")
        self.assertIsNotNone(failed.video_message_id)
        self.assertIsNone(failed.delivered_at)
        self.assertIn(package.package_id, [
            item.package_id
            for item in self.services.packages.pending_delivery(self.doc_scope)
        ])

        retried = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(retried.status, MANUAL_PUBLICATION_PENDING)
        self.assertIsNotNone(retried.delivered_at)
        # The video was uploaded once and never re-sent on the retry.
        self.assertEqual(self.worker.upload_count("video"), 1)
        self.assertEqual(len(self.worker.deliveries), 2)

    def test_unreachable_worker_records_the_blocker_and_keeps_the_package(self) -> None:
        self.services.packages.cloud = CloudflarePublishingClient(
            CloudflareSettings(endpoint="http://127.0.0.1:1", secret=SECRET)
        )
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )

        blocked = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(blocked.status, TELEGRAM_DELIVERY_FAILED)
        self.assertIn("unreachable", blocked.error or "")
        self.assertIn("retry", (blocked.error or "").lower())
        self.assertIsNone(blocked.delivered_at)

        # The render and the publication survive; only delivery is blocked.
        self.assertTrue(Path(blocked.video_path).is_file())
        row = self.services.connection.execute(
            "SELECT status FROM publications WHERE publication_id = ?",
            (publication.publication_id,),
        ).fetchone()
        self.assertEqual(row["status"], "AWAITING_APPROVAL")
        self.assertEqual(
            [item.package_id for item in self.services.packages.pending_delivery(self.doc_scope)],
            [blocked.package_id],
        )

    def test_documentary_and_football_packages_are_isolated(self) -> None:
        doc_publication = self._publication(self.doc_scope, title="Northgate Signal")
        ball_publication = self._publication(
            self.football_scope, title="Pressing Traps"
        )
        doc_package = self._deliver(self.doc_scope, doc_publication)
        ball_package = self._deliver(self.football_scope, ball_publication)

        self.assertEqual(doc_package.channel_slug, "shadow-files")
        self.assertEqual(ball_package.channel_slug, "football")
        self.assertEqual(doc_package.category_id, "24")
        self.assertEqual(ball_package.category_id, "17")

        stored = {
            (stored["payload"]["channel"]["slug"], package_id): stored
            for (slug, package_id), stored in self.worker.packages.items()
        }
        doc_stored = stored[("shadow-files", doc_package.package_id)]
        ball_stored = stored[("football", ball_package.package_id)]
        self.assertEqual(doc_stored["payload"]["package"]["title"], "Northgate Signal")
        self.assertEqual(ball_stored["payload"]["package"]["title"], "Pressing Traps")
        self.assertEqual(ball_stored["payload"]["channel"]["name"], self.football.name)
        self.assertNotEqual(
            self.worker.packages[("shadow-files", doc_package.package_id)]["files"].get("video"),
            None,
        )

        # Package reads are channel scoped in the platform database.
        self.assertEqual(
            self.services.packages.get(self.doc_scope, doc_package.package_id).title,
            "Northgate Signal",
        )
        with self.assertRaises(Exception):
            self.services.packages.get(self.football_scope, doc_package.package_id)

    def test_mark_published_still_only_records_the_manual_outcome(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self._deliver(self.doc_scope, publication)
        marked = self.services.packages.mark_published(
            self.doc_scope,
            package.package_id,
            actor="owner",
            youtube_url="https://www.youtube.com/watch?v=manual",
        )
        self.assertEqual(marked.status, MANUALLY_PUBLISHED)
        row = self.services.connection.execute(
            "SELECT status, youtube_video_id FROM publications WHERE publication_id = ?",
            (publication.publication_id,),
        ).fetchone()
        self.assertEqual(row["status"], "AWAITING_APPROVAL")
        self.assertIsNone(row["youtube_video_id"])

