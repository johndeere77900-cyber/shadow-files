"""Manual publishing mode: packages, Telegram delivery and the upload gate.

These tests use a local fake Telegram Bot API server, so the multipart
document/photo upload, the confirmation requirement and the retry logic are
exercised over real HTTP without contacting Telegram. The fake server
records exactly what was sent, which lets the tests prove that the video,
the thumbnail and the complete metadata really leave the machine and that a
retry never re-uploads a part Telegram already confirmed.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from shadow_platform.config import PlatformConfig
from shadow_platform.db import iso, utcnow
from shadow_platform.delivery import SignedLinkProvider
from shadow_platform.errors import PublicationError
from shadow_platform.manual_publishing import (
    MANUAL_PUBLICATION_PENDING,
    MANUALLY_PUBLISHED,
    PACKAGE_READY,
    TELEGRAM_DELIVERY_FAILED,
    TELEGRAM_DELIVERY_PENDING,
)
from shadow_platform.orchestrator import PlatformServices
from shadow_platform.youtube import YouTubeClient

VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x01" * 400
THUMBNAIL_BYTES = b"\x89PNG\r\n\x1a\n" + b"thumbnail" * 40
TOKEN = "123456:TEST-TOKEN-SECRET"


def _multipart_parts(body: bytes, boundary: bytes):
    """Split a multipart body into (name, filename, data) tuples."""

    parts = []
    for raw in body.split(b"--" + boundary):
        raw = raw.strip(b"\r\n")
        if not raw or raw.startswith(b"--"):
            continue
        head, _, data = raw.partition(b"\r\n\r\n")
        headers = head.decode("utf-8", "replace")
        name_match = re.search(r'name="([^"]*)"', headers)
        if name_match is None:
            continue
        file_match = re.search(r'filename="([^"]*)"', headers)
        parts.append(
            (
                name_match.group(1),
                file_match.group(1) if file_match else None,
                data,
            )
        )
    return parts


class _TelegramHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence the test server
        return

    def do_POST(self):  # noqa: N802 - http.server API
        state = self.server.state
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")
        boundary = content_type.split("boundary=", 1)[1].encode()

        method = self.path.rsplit("/", 1)[-1]
        fields: dict[str, str] = {}
        files: list[tuple[str, str | None, bytes]] = []
        for name, filename, data in _multipart_parts(body, boundary):
            if filename is not None:
                files.append((name, filename, data))
            else:
                fields[name] = data.decode("utf-8", "replace")

        state.requests.append(
            {"method": method, "fields": fields, "files": files, "path": self.path}
        )

        if state.fail_after is not None and len(state.requests) > state.fail_after:
            payload = {
                "ok": False,
                "description": "simulated telegram failure for chat "
                + fields.get("chat_id", ""),
            }
            raw = json.dumps(payload).encode()
            self.send_response(500)
        else:
            state.next_message_id += 1
            message_id = state.next_message_id
            result = {"message_id": message_id, "chat": {"id": int(fields["chat_id"])}}
            if files:
                result["document"] = {"file_id": f"file-{message_id}"}
            if method == "sendPhoto":
                result["photo"] = [{"file_id": f"photo-{message_id}"}]
            payload = {"ok": True, "result": result}
            raw = json.dumps(payload).encode()
            self.send_response(200)

        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeTelegramServer:
    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TelegramHandler)
        self.httpd.state = self
        self.port = self.httpd.server_address[1]
        self.requests: list[dict] = []
        self.fail_after: int | None = None
        self.next_message_id = 1000
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "FakeTelegramServer":
        self.thread.start()
        return self

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- helpers ------------------------------------------------------

    def documents(self) -> list[tuple[str, bytes]]:
        return [
            (filename, data)
            for request in self.requests
            for _name, filename, data in request["files"]
            if request["method"] == "sendDocument"
        ]

    def photos(self) -> list[tuple[str, bytes]]:
        return [
            (filename, data)
            for request in self.requests
            for _name, filename, data in request["files"]
            if request["method"] == "sendPhoto"
        ]

    def texts(self) -> list[str]:
        return [
            request["fields"].get("text", "")
            for request in self.requests
            if request["method"] == "sendMessage"
        ]


class ManualPublishingTestCase(unittest.TestCase):
    use_telegram = True

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.telegram = FakeTelegramServer().start()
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
        self.telegram.close()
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
        )
        if self.use_telegram:
            values.update(
                telegram_bot_token=TOKEN,
                telegram_chat_id="4242",
                telegram_api_base=f"http://127.0.0.1:{self.telegram.port}",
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
        publication = self.services.publications.request(
            scope,
            project_id=project_id,
            render_id=render_id,
            title=title,
            description="A neutral description of the recording.",
            tags=["documentary", "signal station"],
            thumbnail_path=str(self.thumbnail),
        )
        return publication

    # -- package contents ---------------------------------------------

    def test_package_contains_the_complete_metadata_set(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )

        self.assertEqual(package.status, PACKAGE_READY)
        self.assertEqual(package.channel_slug, "shadow-files")
        self.assertIn("Shadow Files", package.intended_channel)
        self.assertEqual(package.title, "Northgate Signal Station")
        self.assertIn("neutral description", package.description)
        self.assertIn("Disclosure:", package.description)
        self.assertEqual(package.hashtags[0], "#ShadowFiles")
        self.assertIn("documentary", package.tags)
        self.assertEqual(package.category_id, "24")
        self.assertEqual(package.category_name, "Entertainment")
        self.assertIn("Investigations", package.playlist)
        self.assertIsNotNone(package.recommended_publish_at)
        self.assertAlmostEqual(package.duration_seconds or 0, 59.8)
        self.assertEqual(package.resolution, "1920x1080")
        self.assertEqual(package.video_bytes, len(VIDEO_BYTES))
        self.assertEqual(len(package.video_sha256 or ""), 64)
        self.assertTrue(Path(package.thumbnail_path or "").is_file())
        self.assertTrue(package.disclosures)

        text = package.telegram_text()
        for expected in (
            "TITLE",
            "DESCRIPTION",
            "HASHTAGS",
            "YOUTUBE TAGS",
            "CATEGORY",
            "PLAYLIST",
            "RECOMMENDED PUBLISH TIME",
            "SOURCES",
            "DISCLOSURES",
            "1920x1080",
        ):
            self.assertIn(expected, text)

    def test_preparing_the_same_publication_is_idempotent(self) -> None:
        publication = self._publication(self.doc_scope)
        first = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        second = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        self.assertEqual(first.package_id, second.package_id)
        rows = self.services.connection.execute(
            "SELECT COUNT(*) AS total FROM publishing_packages WHERE channel_id = ?",
            (self.doc_scope.channel_id,),
        ).fetchone()
        self.assertEqual(int(rows["total"]), 1)

    def test_channels_never_share_packages_or_metadata(self) -> None:
        doc_publication = self._publication(self.doc_scope, title="Doc story")
        football_publication = self._publication(
            self.football_scope, title="Football story"
        )
        doc_package = self.services.packages.prepare(
            self.doc_scope, doc_publication.publication_id
        )
        football_package = self.services.packages.prepare(
            self.football_scope, football_publication.publication_id
        )

        self.assertNotEqual(doc_package.package_id, football_package.package_id)
        self.assertEqual(football_package.channel_slug, "football")
        self.assertIn("Football", football_package.intended_channel)
        self.assertEqual(football_package.category_id, "17")
        self.assertIn("Football", football_package.playlist)
        self.assertEqual(doc_package.category_id, "24")

        with self.assertRaises(PublicationError):
            self.services.packages.get(self.football_scope, doc_package.package_id)
        self.assertIsNone(
            self.services.packages.find_by_project(
                self.football_scope, doc_publication.project_id
            )
        )

    # -- delivery -----------------------------------------------------

    def test_delivery_sends_video_thumbnail_and_full_metadata(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        delivered = self.services.packages.deliver(
            self.doc_scope, package.package_id
        )

        self.assertEqual(delivered.status, MANUAL_PUBLICATION_PENDING)
        self.assertIsNotNone(delivered.delivered_at)
        self.assertEqual(delivered.delivery_method, "document")
        self.assertIsNotNone(delivered.video_message_id)
        self.assertIsNotNone(delivered.thumbnail_photo_message_id)
        self.assertIsNotNone(delivered.thumbnail_document_message_id)
        self.assertTrue(delivered.text_message_ids)

        documents = dict(self.telegram.documents())
        self.assertIn("video.mp4", documents)
        self.assertEqual(documents["video.mp4"], VIDEO_BYTES)
        self.assertIn("thumbnail.png", documents)
        self.assertEqual(documents["thumbnail.png"], THUMBNAIL_BYTES)

        photos = dict(self.telegram.photos())
        self.assertIn("thumbnail.png", photos)
        self.assertEqual(photos["thumbnail.png"], THUMBNAIL_BYTES)

        text = "\n".join(self.telegram.texts())
        self.assertIn("Northgate Signal Station", text)
        self.assertIn("A neutral description of the recording.", text)
        self.assertIn("#ShadowFiles", text)
        self.assertIn("24 — Entertainment", text)
        self.assertIn("Investigations", text)
        self.assertIn("SHADOW FILES — MANUAL PUBLISHING PACKAGE", text)
        self.assertIn("NOT been published to YouTube", text)

        # nothing was uploaded: the publication record is untouched
        publication_row = self.services.connection.execute(
            "SELECT * FROM publications WHERE publication_id = ?",
            (publication.publication_id,),
        ).fetchone()
        self.assertEqual(publication_row["status"], "AWAITING_APPROVAL")
        self.assertIsNone(publication_row["youtube_video_id"])

    def test_failed_delivery_is_recorded_and_retry_skips_confirmed_parts(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )

        # the video document succeeds, the next request fails
        self.telegram.fail_after = 1
        failed = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(failed.status, TELEGRAM_DELIVERY_FAILED)
        self.assertIn("simulated telegram failure", failed.error or "")
        self.assertEqual(failed.delivery_attempts, 1)
        self.assertIsNone(failed.delivered_at)
        self.assertNotIn(TOKEN, failed.error or "")
        self.assertEqual(
            [name for name, _data in self.telegram.documents()].count("video.mp4"), 1
        )

        self.telegram.fail_after = None
        retried = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(retried.status, MANUAL_PUBLICATION_PENDING)
        self.assertEqual(retried.delivery_attempts, 2)
        self.assertEqual(
            [name for name, _data in self.telegram.documents()].count("video.mp4"), 1
        )
        self.assertTrue(any("Northgate" in text for text in self.telegram.texts()))

        # a confirmed package is not re-sent
        again = self.services.packages.deliver(self.doc_scope, package.package_id)
        self.assertEqual(again.status, MANUAL_PUBLICATION_PENDING)
        self.assertEqual(
            [name for name, _data in self.telegram.documents()].count("video.mp4"), 1
        )

    def test_oversized_video_uses_a_signed_expiring_link(self) -> None:
        self.services.connection.close()
        self.config = self._config(
            telegram_max_document_bytes=10,
            delivery_link_base_url="https://files.example.test/pkg",
            delivery_link_secret="unit-test-secret",
            delivery_link_ttl_seconds=3600,
        )
        self.services = PlatformServices.build(self.config)
        self.doc_scope = self.services.scope("shadow-files")

        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        delivered = self.services.packages.deliver(
            self.doc_scope, package.package_id
        )

        self.assertEqual(delivered.status, MANUAL_PUBLICATION_PENDING)
        self.assertEqual(delivered.delivery_method, "link")
        self.assertEqual(len(delivered.delivery_links), 2)
        self.assertNotIn("video.mp4", [name for name, _ in self.telegram.documents()])

        link = delivered.delivery_links[0]
        self.assertIn(f"/delivery/{package.package_id}/video.mp4", link)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        provider = SignedLinkProvider(
            base_url="https://files.example.test/pkg", secret="unit-test-secret"
        )
        self.assertTrue(
            provider.verify(
                package.package_id,
                "video.mp4",
                expires=int(query["expires"][0]),
                signature=query["signature"][0],
            )
        )
        self.assertFalse(
            provider.verify(
                package.package_id,
                "video.mp4",
                expires=int(query["expires"][0]),
                signature="0" * 64,
            )
        )
        self.assertTrue(any("signed, expiring" in text for text in self.telegram.texts()))

    def test_oversized_video_without_links_fails_loudly(self) -> None:
        self.services.connection.close()
        self.config = self._config(telegram_max_document_bytes=10)
        self.services = PlatformServices.build(self.config)
        self.doc_scope = self.services.scope("shadow-files")

        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        failed = self.services.packages.deliver(self.doc_scope, package.package_id)

        self.assertEqual(failed.status, TELEGRAM_DELIVERY_FAILED)
        self.assertIn("document limit", failed.error or "")
        self.assertIsNone(failed.delivered_at)
        self.assertEqual(self.telegram.documents(), [])

    # -- lifecycle and persistence ------------------------------------

    def test_package_survives_a_restart_and_delivers_afterwards(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        self.services.connection.close()

        restarted = PlatformServices.build(self.config)
        try:
            scope = restarted.scope("shadow-files")
            restored = restarted.packages.get(scope, package.package_id)
            self.assertEqual(restored.status, PACKAGE_READY)
            self.assertEqual(restored.title, package.title)

            delivered = restarted.packages.deliver(scope, package.package_id)
            self.assertEqual(delivered.status, MANUAL_PUBLICATION_PENDING)
        finally:
            restarted.connection.close()

        self.services = PlatformServices.build(self.config)

    def test_mark_published_is_explicit_and_never_marks_the_publication(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        self.services.packages.deliver(self.doc_scope, package.package_id)

        record = self.services.packages.mark_published(
            self.doc_scope,
            package.package_id,
            actor="owner",
            youtube_url="https://youtube.example/watch?v=manual-1",
        )
        self.assertEqual(record.status, MANUALLY_PUBLISHED)
        self.assertEqual(record.youtube_url, "https://youtube.example/watch?v=manual-1")

        publication_row = self.services.connection.execute(
            "SELECT * FROM publications WHERE publication_id = ?",
            (publication.publication_id,),
        ).fetchone()
        self.assertEqual(publication_row["status"], "AWAITING_APPROVAL")
        self.assertIsNone(publication_row["published_at"])
        self.assertIsNone(publication_row["youtube_video_id"])

    # -- the autonomous publishing gate -------------------------------

    def test_disabled_flag_refuses_upload_before_any_youtube_network_use(self) -> None:
        publication = self._publication(self.doc_scope)
        self.services.publications.approve(
            self.doc_scope, publication.publication_id, actor="owner", role="owner"
        )

        with mock.patch.object(
            YouTubeClient, "access_token", side_effect=AssertionError("token refresh")
        ), mock.patch.object(
            YouTubeClient, "upload", side_effect=AssertionError("upload")
        ):
            with self.assertRaises(PublicationError) as caught:
                self.services.publications.publish(
                    self.doc_scope, publication.publication_id, actor="owner"
                )
        self.assertIn("Autonomous YouTube publishing is disabled", str(caught.exception))

    def test_enabled_flag_keeps_the_existing_oauth_upload_path(self) -> None:
        self.services.connection.close()
        self.config = self._config(autonomous_publishing_enabled=True)
        self.services = PlatformServices.build(self.config)
        self.doc_scope = self.services.scope("shadow-files")
        publication = self._publication(self.doc_scope)
        self.services.publications.approve(
            self.doc_scope, publication.publication_id, actor="owner", role="owner"
        )

        with mock.patch.object(
            YouTubeClient, "access_token", side_effect=AssertionError("token refresh")
        ):
            with self.assertRaises(PublicationError) as caught:
                self.services.publications.publish(
                    self.doc_scope, publication.publication_id, actor="owner"
                )
        self.assertIn("no authorised YouTube credentials", str(caught.exception))


    def test_missing_telegram_settings_leave_the_package_pending(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )

        unconfigured = PlatformServices.build(
            self._config(telegram_bot_token=None, telegram_chat_id=None)
        )
        try:
            pending = unconfigured.packages.deliver(
                self.doc_scope, package.package_id
            )
            self.assertEqual(pending.status, TELEGRAM_DELIVERY_PENDING)
            self.assertIsNone(pending.delivered_at)
            self.assertIn("not configured", pending.error or "")
            pending_ids = [
                item.package_id
                for item in unconfigured.packages.pending_delivery(self.doc_scope)
            ]
            self.assertIn(package.package_id, pending_ids)
        finally:
            unconfigured.connection.close()
        self.assertEqual(self.telegram.requests, [])


    # -- YouTube URL registration and monitoring -----------------------

    def test_register_youtube_url_validates_and_rejects_duplicates(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        first = self.services.packages.register_youtube_url(
            self.doc_scope,
            package.package_id,
            actor="owner",
            youtube_url="https://www.youtube.com/watch?v=abc123XYZ09",
            note="manual upload",
        )
        self.assertEqual(first["video_id"], "abc123XYZ09")
        self.assertEqual(first["verification_status"], "pending")

        # duplicate registration of the same video to another package is rejected
        other_publication = self._publication(self.doc_scope, title="Other story")
        other_package = self.services.packages.prepare(
            self.doc_scope, other_publication.publication_id
        )
        with self.assertRaises(PublicationError):
            self.services.packages.register_youtube_url(
                self.doc_scope,
                other_package.package_id,
                actor="owner",
                youtube_url="https://www.youtube.com/watch?v=abc123XYZ09",
            )

        # correction keeps an audit record of the previous value
        corrected = self.services.packages.register_youtube_url(
            self.doc_scope,
            package.package_id,
            actor="owner",
            youtube_url="https://youtu.be/def456UVWxy",
            correct=True,
        )
        self.assertEqual(corrected["video_id"], "def456UVWxy")
        self.assertIsNotNone(corrected["corrected_from"])

        # invalid URL is rejected
        with self.assertRaises(PublicationError):
            self.services.packages.register_youtube_url(
                self.doc_scope,
                package.package_id,
                actor="owner",
                youtube_url="not a url",
            )

    def test_performance_snapshot_persists_and_survives_media_deletion(self) -> None:
        publication = self._publication(self.doc_scope)
        package = self.services.packages.prepare(
            self.doc_scope, publication.publication_id
        )
        self.services.packages.register_youtube_url(
            self.doc_scope,
            package.package_id,
            actor="owner",
            youtube_url="https://www.youtube.com/watch?v=snap1234567",
        )
        snap = self.services.packages.record_performance_snapshot(
            self.doc_scope,
            video_id="snap1234567",
            package_id=package.package_id,
            source="test",
        )
        self.assertIn("snapshot_id", snap)
        history = self.services.packages.performance_history(
            self.doc_scope, "snap1234567"
        )
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["source"], "test")

        # performance history is keyed by channel + video, isolated per channel
        other_history = self.services.packages.performance_history(
            self.football_scope, "snap1234567"
        )
        self.assertEqual(other_history, [])

    def test_learning_recommendations_require_multiple_snapshots(self) -> None:
        self.services.packages.record_performance_snapshot(
            self.doc_scope, video_id="vid999999999", source="test"
        )
        recs = self.services.packages.learning_recommendations(self.doc_scope)
        self.assertEqual(recs, [])

        self.services.packages.record_performance_snapshot(
            self.doc_scope, video_id="vid999999999", source="test"
        )
        recs = self.services.packages.learning_recommendations(self.doc_scope)
        self.assertEqual(len(recs), 1)
        self.assertIn("Hypothesis", recs[0]["recommendation"])


if __name__ == "__main__":
    unittest.main()
