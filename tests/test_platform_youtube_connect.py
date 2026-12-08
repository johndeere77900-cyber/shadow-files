"""OAuth onboarding and YouTube upload tests.

Everything runs against a local fake Google endpoints server: no real
Google account, network call or secret is involved.
"""

from __future__ import annotations

import http.server
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from shadow_platform import oauth
from shadow_platform import youtube as youtube_module
from shadow_platform.config import PlatformConfig
from shadow_platform.errors import PublicationError
from shadow_platform.youtube import (
    MONETARY_METRICS,
    SCOPE_YOUTUBE_ANALYTICS,
    SCOPE_YOUTUBE_MONETARY,
    UploadRequest,
    YouTubeClient,
    YouTubeCredentials,
)


class _FakeGoogleHandler(http.server.BaseHTTPRequestHandler):
    """A tiny stand-in for Google's token, channel and upload endpoints."""

    server_version = "FakeGoogle/1.0"

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    @property
    def state(self):
        return self.server.state  # type: ignore[attr-defined]

    def _send(self, status: int, payload=None, headers=None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)

        if parsed.path == "/token":
            form = urllib.parse.parse_qs(body.decode("utf-8"))
            grant = (form.get("grant_type") or [""])[0]
            self.state["token_requests"].append(grant)
            if grant == "authorization_code":
                if (form.get("code") or [""])[0] != "auth-code":
                    self._send(400, {"error": "invalid_grant"})
                    return
                if not (form.get("code_verifier") or [""])[0]:
                    self._send(400, {"error": "invalid_request"})
                    return
                self._send(
                    200,
                    {
                        "access_token": "access-1",
                        "refresh_token": "refresh-1",
                        "expires_in": 3600,
                        "scope": " ".join(self.state["scopes"]),
                    },
                )
                return
            if grant == "refresh_token":
                if (form.get("refresh_token") or [""])[0] != "refresh-1":
                    self._send(400, {"error": "invalid_grant"})
                    return
                self.state["refreshes"] += 1
                self._send(
                    200,
                    {
                        "access_token": f"access-{self.state['refreshes'] + 1}",
                        "expires_in": 3600,
                    },
                )
                return
            self._send(400, {"error": "unsupported_grant_type"})
            return

        if parsed.path == "/upload":
            self.state["bytes_received"] = 0
            self.state["uploads_started"] += 1
            self._send(
                200,
                None,
                {"Location": f"{self.state['base_url']}/session/session-1"},
            )
            return

        self._send(404, {"error": "not found"})

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/channels":
            if not self.headers.get("Authorization", "").startswith("Bearer access-"):
                self._send(401, {"error": {"status": "UNAUTHENTICATED"}})
                return
            if self.state["identity_status"] != 200:
                self._send(
                    self.state["identity_status"],
                    {
                        "error": {
                            "status": "PERMISSION_DENIED",
                            "message": "Request had insufficient authentication scopes.",
                        }
                    },
                )
                return
            self._send(
                200,
                {
                    "items": [
                        {
                            "id": "UC-shadow-test",
                            "snippet": {"title": "Shadow Test Channel"},
                        }
                    ]
                },
            )
            return
        self._send(404, {"error": "not found"})

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.path.startswith("/session/"):
            self._send(404, {"error": "not found"})
            return

        if self.state["fail_puts"] > 0:
            self.state["fail_puts"] -= 1
            self._send(503, {"error": {"message": "backend error"}})
            return

        content_range = self.headers.get("Content-Range", "")
        if content_range.startswith("bytes */"):
            received = self.state["bytes_received"]
            if received == 0:
                self._send(308, None)
            else:
                self._send(308, None, {"Range": f"bytes=0-{received - 1}"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        chunk = self.rfile.read(length)
        self.state["bytes_received"] += len(chunk)
        if self.state["bytes_received"] >= self.state["total"]:
            self._send(200, {"id": "video-123"})
            return
        self._send(308, None, {"Range": f"bytes=0-{self.state['bytes_received'] - 1}"})


class FakeGoogleServer:
    def __init__(self) -> None:
        self.httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _FakeGoogleHandler
        )
        self.httpd.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.httpd.state = {  # type: ignore[attr-defined]
            "base_url": self.base,
            "scopes": oauth.scopes_for(),
            "token_requests": [],
            "refreshes": 0,
            "uploads_started": 0,
            "bytes_received": 0,
            "total": 0,
            "fail_puts": 0,
            "identity_status": 200,
        }
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, name="fake-google", daemon=True
        )
        self.thread.start()

    @property
    def state(self):
        return self.httpd.state  # type: ignore[attr-defined]

    def endpoints(self) -> oauth.OAuthEndpoints:
        return oauth.OAuthEndpoints(
            authorize_url=f"{self.base}/authorize",
            token_url=f"{self.base}/token",
            channels_url=f"{self.base}/channels",
        )

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class OAuthTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = PlatformConfig(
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
        )
        self.config.ensure_directories()
        self.google = FakeGoogleServer()

    def tearDown(self) -> None:
        self.google.close()
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------

    def _connect(self, **kwargs) -> oauth.ConnectionResult:
        def browser(url: str) -> None:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            redirect = params["redirect_uri"][0]
            state = params["state"][0]

            def hit() -> None:
                time.sleep(0.05)
                callback = (
                    f"{redirect}?code=auth-code&state={urllib.parse.quote(state)}"
                )
                with urllib.request.urlopen(callback, timeout=5) as response:
                    response.read()

            threading.Thread(target=hit, daemon=True).start()

        return oauth.connect_youtube(
            self.config,
            "shadow-files",
            client=oauth.OAuthClientConfig("client-id", "client-secret"),
            endpoints=self.google.endpoints(),
            browser_opener=browser,
            announce=lambda message: None,
            timeout=10,
            **kwargs,
        )


class AuthorizationUrlTests(unittest.TestCase):
    def test_url_requests_offline_consent_pkce_and_narrow_scopes(self) -> None:
        url = oauth.authorization_url(
            oauth.DEFAULT_ENDPOINTS,
            client_id="client-id",
            redirect_uri="http://127.0.0.1:9999/oauth2/callback",
            scopes=oauth.scopes_for(),
            state="state-1",
            code_challenge="challenge-1",
        )
        parsed = urllib.parse.urlsplit(url)
        params = urllib.parse.parse_qs(parsed.query)

        self.assertEqual(parsed.netloc, "accounts.google.com")
        self.assertEqual(params["access_type"], ["offline"])
        self.assertEqual(params["prompt"], ["consent"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["state"], ["state-1"])
        self.assertEqual(
            params["redirect_uri"], ["http://127.0.0.1:9999/oauth2/callback"]
        )
        scopes = params["scope"][0].split(" ")
        self.assertIn("https://www.googleapis.com/auth/youtube.upload", scopes)
        self.assertIn(SCOPE_YOUTUBE_ANALYTICS, scopes)
        self.assertNotIn(SCOPE_YOUTUBE_MONETARY, scopes)
        self.assertNotIn("https://www.googleapis.com/auth/youtube.readonly", scopes)

    def test_monetary_and_identity_scopes_are_opt_in(self) -> None:
        scopes = oauth.scopes_for(monetary_analytics=True, identity_scope=True)
        self.assertIn(SCOPE_YOUTUBE_MONETARY, scopes)
        self.assertIn("https://www.googleapis.com/auth/youtube.readonly", scopes)

    def test_callback_listener_refuses_non_loopback_bind(self) -> None:
        with self.assertRaises(Exception):
            oauth.AuthorizationListener(host="0.0.0.0")

    def test_credential_directory_is_gitignored(self) -> None:
        gitignore = Path(__file__).resolve().parents[1] / ".gitignore"
        entries = {
            line.strip() for line in gitignore.read_text(encoding="utf-8").splitlines()
        }
        self.assertIn("credentials/", entries)


class ConnectFlowTests(OAuthTestCase):
    def test_connect_stores_secure_credentials_and_verifies_identity(self) -> None:
        result = self._connect()

        self.assertTrue(result.identity_verified, result.detail)
        self.assertEqual(result.channel_title, "Shadow Test Channel")
        self.assertEqual(result.channel_id, "UC-shadow-test")
        self.assertNotIn(SCOPE_YOUTUBE_MONETARY, result.scopes)

        path = Path(result.credential_path)
        self.assertTrue(path.is_file())
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["refresh_token"], "refresh-1")
        self.assertEqual(stored["channel_title"], "Shadow Test Channel")
        self.assertIn(
            "https://www.googleapis.com/auth/youtube.upload", stored["scopes"]
        )

        # the public result never contains a credential
        serialised = json.dumps(result.as_dict())
        self.assertNotIn("refresh-1", serialised)
        self.assertNotIn("client-secret", serialised)

    def test_connection_status_refreshes_a_token_without_exposing_secrets(self) -> None:
        self._connect()
        status = oauth.inspect_connection(
            self.config, "shadow-files", endpoints=self.google.endpoints()
        )

        self.assertTrue(status.connected, status.detail)
        self.assertTrue(status.token_refresh_ok)
        self.assertTrue(status.identity_verified)
        self.assertEqual(status.channel_title, "Shadow Test Channel")
        self.assertGreaterEqual(self.google.state["refreshes"], 1)
        serialised = json.dumps(status.as_dict())
        self.assertNotIn("refresh-1", serialised)
        self.assertNotIn("client-secret", serialised)

    def test_missing_identity_scope_is_reported_not_hidden(self) -> None:
        self.google.state["identity_status"] = 403
        result = self._connect()

        self.assertFalse(result.identity_verified)
        self.assertIn("identity", result.detail.lower())
        self.assertIn("authorised", result.detail.lower())
        self.assertTrue(Path(result.credential_path).is_file())

        status = oauth.inspect_connection(
            self.config, "shadow-files", endpoints=self.google.endpoints()
        )
        self.assertTrue(status.connected)
        self.assertTrue(status.token_refresh_ok)
        self.assertFalse(status.identity_verified)

    def test_state_mismatch_aborts_without_writing_credentials(self) -> None:
        def browser(url: str) -> None:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            redirect = params["redirect_uri"][0]

            def hit() -> None:
                time.sleep(0.05)
                with urllib.request.urlopen(
                    f"{redirect}?code=auth-code&state=wrong-state", timeout=5
                ) as response:
                    response.read()

            threading.Thread(target=hit, daemon=True).start()

        with self.assertRaises(oauth.OAuthError) as raised:
            oauth.connect_youtube(
                self.config,
                "shadow-files",
                client=oauth.OAuthClientConfig("client-id", "client-secret"),
                endpoints=self.google.endpoints(),
                browser_opener=browser,
                announce=lambda message: None,
                timeout=10,
            )
        self.assertIn("state", str(raised.exception).lower())
        self.assertFalse(
            YouTubeClient.credential_path(self.config, "shadow-files").exists()
        )

    def test_revoked_refresh_token_gives_a_clear_error(self) -> None:
        YouTubeClient.save_credentials(
            self.config,
            "shadow-files",
            YouTubeCredentials(
                client_id="client-id",
                client_secret="client-secret",
                refresh_token="revoked-token",
                token_uri=self.google.base + "/token",
            ),
        )

        status = oauth.inspect_connection(
            self.config, "shadow-files", endpoints=self.google.endpoints()
        )
        self.assertFalse(status.connected)
        self.assertIn("invalid_grant", status.detail)
        self.assertIn("connect youtube", status.detail)

    def test_disconnect_disables_the_credential(self) -> None:
        self._connect()
        result = oauth.disconnect(self.config, "shadow-files")

        self.assertTrue(result["disconnected"])
        self.assertFalse(
            YouTubeClient.credential_path(self.config, "shadow-files").exists()
        )
        self.assertTrue(Path(result["disabled_file"]).is_file())
        self.assertEqual(
            oct(Path(result["disabled_file"]).stat().st_mode & 0o777), "0o600"
        )
        self.assertIsNone(
            YouTubeClient.load_credentials(self.config, "shadow-files")
        )


class ResumableUploadTests(OAuthTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.video = self.root / "video.mp4"
        self.video.write_bytes(os.urandom(700_000))
        self.credentials = YouTubeCredentials(
            client_id="client-id",
            client_secret="client-secret",
            refresh_token="refresh-1",
            scopes=(youtube_module.SCOPE_YOUTUBE_UPLOAD, SCOPE_YOUTUBE_ANALYTICS),
            token_uri=self.google.base + "/token",
        )

    def _patched_client(self) -> YouTubeClient:
        patcher = mock.patch.multiple(
            youtube_module,
            UPLOAD_URL=self.google.base + "/upload",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return YouTubeClient(self.config, self.credentials)

    def _request(self) -> UploadRequest:
        return UploadRequest(
            video_path=str(self.video),
            title="Demo upload",
            description="Local upload test",
            tags=("demo",),
            privacy_status="private",
        )

    def test_upload_streams_chunks_and_returns_the_video_id(self) -> None:
        self.google.state["total"] = self.video.stat().st_size
        client = self._patched_client()

        result = client.upload(self._request(), chunk_size=256 * 1024)

        self.assertTrue(result.success, result.error)
        self.assertEqual(result.video_id, "video-123")
        self.assertEqual(result.thumbnail_uploaded, False)
        self.assertEqual(result.bytes_sent, self.video.stat().st_size)
        self.assertEqual(self.google.state["uploads_started"], 1)
        self.assertEqual(self.google.state["bytes_received"], self.video.stat().st_size)

    def test_transient_server_error_is_retried_and_resumed(self) -> None:
        self.google.state["total"] = self.video.stat().st_size
        self.google.state["fail_puts"] = 1
        client = self._patched_client()

        result = client.upload(self._request(), chunk_size=256 * 1024)

        self.assertTrue(result.success, result.error)
        self.assertGreaterEqual(result.attempts, 2)
        self.assertEqual(self.google.state["bytes_received"], self.video.stat().st_size)

    def test_upload_status_reports_progress(self) -> None:
        self.google.state["total"] = self.video.stat().st_size
        client = self._patched_client()
        session = f"{self.google.base}/session/session-1"

        status = client.upload_status(session, self.google.state["total"])

        self.assertEqual(status["status"], "incomplete")
        self.assertEqual(status["offset"], 0)

    def test_invalid_chunk_size_is_refused(self) -> None:
        client = self._patched_client()
        with self.assertRaises(ValueError):
            client.upload(self._request(), chunk_size=1000)


class AnalyticsScopeTests(OAuthTestCase):
    def _client(self, scopes: tuple[str, ...]) -> YouTubeClient:
        return YouTubeClient(
            self.config,
            YouTubeCredentials(
                client_id="client-id",
                client_secret="client-secret",
                refresh_token="refresh-1",
                scopes=scopes,
                token_uri=self.google.base + "/token",
            ),
        )

    def test_analytics_requires_the_analytics_scope(self) -> None:
        client = self._client((youtube_module.SCOPE_YOUTUBE_UPLOAD,))
        with self.assertRaises(PublicationError) as raised:
            client.analytics(start_date="2026-01-01", end_date="2026-01-31")
        self.assertIn(SCOPE_YOUTUBE_ANALYTICS, str(raised.exception))

    def test_monetary_metrics_require_the_monetary_scope(self) -> None:
        metric = sorted(MONETARY_METRICS)[0]
        client = self._client(
            (youtube_module.SCOPE_YOUTUBE_UPLOAD, SCOPE_YOUTUBE_ANALYTICS)
        )
        with self.assertRaises(PublicationError) as raised:
            client.analytics(
                start_date="2026-01-01",
                end_date="2026-01-31",
                metrics=metric,
            )
        self.assertIn("Monetary", str(raised.exception))
        self.assertIn(SCOPE_YOUTUBE_MONETARY, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
