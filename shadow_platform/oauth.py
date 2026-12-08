"""Owner-driven OAuth onboarding for platform connectors.

The owner runs this locally, so the authorization code returns to a
loopback listener on this machine. Secrets never travel through chat,
logs, the database or the repository: the refresh token is written only
to ``credentials/<channel-slug>/youtube.json`` with mode ``0600``.

Only the narrow scopes needed for the enabled features are requested.
``youtube.upload`` lets the connector upload; ``yt-analytics.readonly``
lets it read non-monetary analytics. The monetary analytics scope and the
read-only identity scope are opt-in, because Google's ``channels.list``
does not accept ``youtube.upload`` alone and monetary data is a separate
permission.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from shadow_platform.config import PlatformConfig
from shadow_platform.errors import ConfigurationError, PlatformError, PublicationError
from shadow_platform.youtube import (
    SCOPE_YOUTUBE_ANALYTICS,
    SCOPE_YOUTUBE_MONETARY,
    SCOPE_YOUTUBE_READONLY,
    SCOPE_YOUTUBE_UPLOAD,
    YouTubeClient,
    YouTubeCredentials,
)

DEFAULT_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"

CALLBACK_PATH = "/oauth2/callback"
DEFAULT_TIMEOUT_SECONDS = 300.0


class OAuthError(PlatformError):
    """Raised when owner authorization cannot be completed safely."""


@dataclass(frozen=True)
class OAuthEndpoints:
    """Google endpoints, injectable so the flow can be tested locally."""

    authorize_url: str = DEFAULT_AUTHORIZE_URL
    token_url: str = DEFAULT_TOKEN_URL
    channels_url: str = DEFAULT_CHANNELS_URL


DEFAULT_ENDPOINTS = OAuthEndpoints()


@dataclass(frozen=True)
class OAuthClientConfig:
    """An installed-application OAuth client created in Google Cloud."""

    client_id: str
    client_secret: str
    project_id: str = ""

    def __post_init__(self) -> None:
        if not self.client_id.strip() or not self.client_secret.strip():
            raise ConfigurationError(
                "A Google OAuth client id and client secret are both required."
            )


@dataclass(frozen=True)
class ConnectionResult:
    channel_slug: str
    credential_path: str
    scopes: tuple[str, ...]
    channel_id: str = ""
    channel_title: str = ""
    identity_verified: bool = False
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_slug": self.channel_slug,
            "credential_path": self.credential_path,
            "scopes": list(self.scopes),
            "channel_id": self.channel_id,
            "channel_title": self.channel_title,
            "identity_verified": self.identity_verified,
            "detail": self.detail,
            "secrets": "stored in the credential file only",
        }


@dataclass(frozen=True)
class ConnectionStatus:
    channel_slug: str
    connected: bool
    token_refresh_ok: bool = False
    identity_verified: bool = False
    channel_id: str = ""
    channel_title: str = ""
    scopes: tuple[str, ...] = ()
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_slug": self.channel_slug,
            "connected": self.connected,
            "token_refresh_ok": self.token_refresh_ok,
            "identity_verified": self.identity_verified,
            "channel_id": self.channel_id,
            "channel_title": self.channel_title,
            "scopes": list(self.scopes),
            "detail": self.detail,
        }


def scopes_for(
    *, monetary_analytics: bool = False, identity_scope: bool = False
) -> tuple[str, ...]:
    """Return the scope set for one channel connection."""

    scopes = [SCOPE_YOUTUBE_UPLOAD, SCOPE_YOUTUBE_ANALYTICS]
    if identity_scope:
        scopes.append(SCOPE_YOUTUBE_READONLY)
    if monetary_analytics:
        scopes.append(SCOPE_YOUTUBE_MONETARY)
    return tuple(scopes)


def load_client_config(path: str | Path) -> OAuthClientConfig:
    """Read a downloaded Google OAuth client JSON (installed-app type)."""

    target = Path(path)
    if not target.is_file():
        raise ConfigurationError(f"OAuth client file not found: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"OAuth client file is not valid JSON: {target}"
        ) from exc

    section = data.get("installed") or data.get("web") or data
    if not isinstance(section, dict):
        raise ConfigurationError("OAuth client file has an unexpected structure.")
    client_id = str(section.get("client_id", "")).strip()
    client_secret = str(section.get("client_secret", "")).strip()
    if not client_id or not client_secret:
        raise ConfigurationError(
            "OAuth client file must contain client_id and client_secret."
        )
    return OAuthClientConfig(
        client_id=client_id,
        client_secret=client_secret,
        project_id=str(section.get("project_id", "")),
    )


# -- PKCE and URLs -----------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) for PKCE S256."""

    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorization_url(
    endpoints: OAuthEndpoints,
    *,
    client_id: str,
    redirect_uri: str,
    scopes: Sequence[str],
    state: str,
    code_challenge: str,
) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{endpoints.authorize_url}?{query}"


# -- loopback callback ------------------------------------------------


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Accept exactly one authorization redirect; never log the query."""

    server_version = "ShadowOAuth/1.0"

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != CALLBACK_PATH:
            self._respond(404, b"Not found", "text/plain; charset=utf-8")
            return
        params = {
            key: values[0]
            for key, values in urllib.parse.parse_qs(parsed.query).items()
            if values
        }
        self.server.result = params  # type: ignore[attr-defined]
        body = (
            b"<html><head><title>Shadow Files</title></head><body>"
            b"<h1>Authorization received</h1>"
            b"<p>You can close this window and return to the terminal.</p>"
            b"</body></html>"
        )
        self._respond(200, body, "text/html; charset=utf-8")

    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        # The callback query contains a single-use code; it must never be logged.
        return


class AuthorizationListener:
    """A loopback HTTP listener for the OAuth redirect."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ConfigurationError(
                "The OAuth callback listener must bind to a loopback address."
            )
        self._host = host
        self._port = port
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise PlatformError("Authorization listener is not running.")
        return int(self._server.server_address[1])

    @property
    def redirect_uri(self) -> str:
        host = "127.0.0.1" if self._host in {"localhost", "::1"} else self._host
        return f"http://{host}:{self.port}{CALLBACK_PATH}"

    def start(self) -> "AuthorizationListener":
        server = http.server.ThreadingHTTPServer((self._host, self._port), _CallbackHandler)
        server.result = None  # type: ignore[attr-defined]
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, name="oauth-callback", daemon=True
        )
        self._thread.start()
        return self

    def wait(self, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, str]:
        if self._server is None:
            raise PlatformError("Authorization listener is not running.")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self._server.result  # type: ignore[attr-defined]
            if result is not None:
                return dict(result)
            time.sleep(0.05)
        raise OAuthError(
            f"No authorization response arrived within {int(timeout)} seconds. "
            "Run the connect command again."
        )

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "AuthorizationListener":
        return self.start()

    def __exit__(self, *_: Any) -> None:
        self.close()


# -- token exchange ---------------------------------------------------


def _safe_error_detail(exc: urllib.error.HTTPError) -> str:
    """Extract Google's error code/message without echoing credentials."""

    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - best effort
        return f"HTTP {exc.code}"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return f"HTTP {exc.code}"
    error = payload.get("error")
    if isinstance(error, dict):
        message = str(error.get("message", ""))
        status = str(error.get("status", ""))
        return f"HTTP {exc.code} {status} {message}".strip()
    description = payload.get("error_description") or ""
    return f"HTTP {exc.code} {error or ''} {description}".strip()


def exchange_code(
    endpoints: OAuthEndpoints,
    client: OAuthClientConfig,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Exchange an authorization code for tokens."""

    payload = urllib.parse.urlencode(
        {
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoints.token_url,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _safe_error_detail(exc)
        if "invalid_grant" in detail:
            raise OAuthError(
                "Google rejected the authorization code (invalid_grant). The code "
                "expires quickly and works once: run the connect command again."
            ) from exc
        raise OAuthError(f"Token exchange failed: {detail}") from exc
    except urllib.error.URLError as exc:
        raise OAuthError(
            f"Google's token endpoint is unreachable: {exc.reason}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise OAuthError("Google's token endpoint returned an invalid response.") from exc


def fetch_channel_identity(
    endpoints: OAuthEndpoints,
    access_token: str,
    *,
    timeout: float = 30.0,
) -> tuple[dict[str, str] | None, str]:
    """Resolve the authorised channel; return (identity, detail)."""

    query = urllib.parse.urlencode({"part": "snippet", "mine": "true"})
    request = urllib.request.Request(
        f"{endpoints.channels_url}?{query}",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _safe_error_detail(exc)
        if exc.code in {401, 403}:
            return None, (
                "authorised, but the channel identity could not be read with the "
                f"granted scopes ({detail}). Reconnect with --identity-scope to add "
                "youtube.readonly."
            )
        raise OAuthError(f"YouTube channel lookup failed: {detail}") from exc
    except urllib.error.URLError as exc:
        return None, f"authorised, but YouTube is unreachable: {exc.reason}"

    items = payload.get("items") or []
    if not items:
        return None, "authorised, but the Google account has no YouTube channel"
    item = items[0]
    return (
        {
            "channel_id": str(item.get("id", "")),
            "channel_title": str((item.get("snippet") or {}).get("title", "")),
        },
        "channel identity confirmed",
    )


# -- connection lifecycle --------------------------------------------


def connect_youtube(
    config: PlatformConfig,
    channel_slug: str,
    *,
    client: OAuthClientConfig,
    scopes: Sequence[str] | None = None,
    endpoints: OAuthEndpoints = DEFAULT_ENDPOINTS,
    open_browser: bool = True,
    browser_opener: Callable[[str], Any] | None = None,
    port: int = 0,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    announce: Callable[[str], None] = print,
) -> ConnectionResult:
    """Run the loopback OAuth flow and store one channel's credentials."""

    requested = tuple(scopes or scopes_for())
    opener = browser_opener or webbrowser.open

    listener = AuthorizationListener(port=port).start()
    try:
        redirect_uri = listener.redirect_uri
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        url = authorization_url(
            endpoints,
            client_id=client.client_id,
            redirect_uri=redirect_uri,
            scopes=requested,
            state=state,
            code_challenge=challenge,
        )
        announce(
            "Open this URL in a browser signed in as the channel owner:\n\n"
            f"{url}\n\n"
            "Waiting for Google to redirect to this machine. The refresh token "
            "is written to the credential file only."
        )
        if open_browser:
            try:
                opener(url)
            except Exception:  # noqa: BLE001 - the URL is printed anyway
                announce("Could not open a browser automatically; use the URL above.")
        params = listener.wait(timeout=timeout)
    finally:
        listener.close()

    if params.get("error"):
        raise OAuthError(
            "Authorization was refused: "
            f"{params.get('error')} {params.get('error_description', '')}".strip()
        )
    if params.get("state") != state:
        raise OAuthError(
            "The authorization response state did not match this request; it was "
            "discarded. Run the connect command again."
        )
    code = params.get("code")
    if not code:
        raise OAuthError("Google did not return an authorization code.")

    token = exchange_code(
        endpoints,
        client,
        code=code,
        redirect_uri=redirect_uri,
        code_verifier=verifier,
    )
    refresh_token = str(token.get("refresh_token", ""))
    if not refresh_token:
        raise OAuthError(
            "Google did not return a refresh token. Remove the app's previous "
            "access at https://myaccount.google.com/permissions and run the "
            "connect command again; offline access requires a fresh consent."
        )
    granted = tuple(
        scope for scope in str(token.get("scope", "")).split(" ") if scope
    ) or requested

    identity: dict[str, str] | None = None
    detail = ""
    access_token = str(token.get("access_token", ""))
    if access_token:
        identity, detail = fetch_channel_identity(endpoints, access_token)

    credentials = YouTubeCredentials(
        client_id=client.client_id,
        client_secret=client.client_secret,
        refresh_token=refresh_token,
        channel_title=(identity or {}).get("channel_title", ""),
        scopes=granted,
        channel_id=(identity or {}).get("channel_id", ""),
        token_uri=endpoints.token_url,
    )
    path = YouTubeClient.save_credentials(config, channel_slug, credentials)

    return ConnectionResult(
        channel_slug=channel_slug,
        credential_path=str(path),
        scopes=granted,
        channel_id=credentials.channel_id,
        channel_title=credentials.channel_title,
        identity_verified=identity is not None,
        detail=detail,
    )


def inspect_connection(
    config: PlatformConfig,
    channel_slug: str,
    *,
    endpoints: OAuthEndpoints = DEFAULT_ENDPOINTS,
    timeout: float = 30.0,
) -> ConnectionStatus:
    """Verify a stored credential by refreshing a token and reading identity."""

    credentials = YouTubeClient.load_credentials(config, channel_slug)
    if credentials is None:
        return ConnectionStatus(
            channel_slug=channel_slug,
            connected=False,
            detail=(
                "No credential file. Run: python -m shadow_platform connect youtube "
                f"--channel {channel_slug}"
            ),
        )

    client = YouTubeClient(config, credentials)
    try:
        access_token = client.access_token(force=True)
    except PublicationError as exc:
        return ConnectionStatus(
            channel_slug=channel_slug,
            connected=False,
            scopes=credentials.scopes,
            detail=str(exc),
        )

    identity, detail = fetch_channel_identity(
        endpoints, access_token, timeout=timeout
    )
    if identity is not None:
        # Keep the stored identity in step with Google without touching secrets.
        if identity["channel_title"] and identity["channel_title"] != credentials.channel_title:
            YouTubeClient.save_credentials(
                config,
                channel_slug,
                YouTubeCredentials(
                    client_id=credentials.client_id,
                    client_secret=credentials.client_secret,
                    refresh_token=credentials.refresh_token,
                    channel_title=identity["channel_title"],
                    scopes=credentials.scopes,
                    channel_id=identity["channel_id"] or credentials.channel_id,
                    token_uri=credentials.token_uri,
                ),
            )
    return ConnectionStatus(
        channel_slug=channel_slug,
        connected=True,
        token_refresh_ok=True,
        identity_verified=identity is not None,
        channel_id=(identity or {}).get("channel_id", credentials.channel_id),
        channel_title=(identity or {}).get("channel_title", credentials.channel_title),
        scopes=credentials.scopes,
        detail=detail,
    )


def disconnect(config: PlatformConfig, channel_slug: str) -> dict[str, Any]:
    """Disable a channel's credential without destroying the audit trail."""

    path = YouTubeClient.credential_path(config, channel_slug)
    if not path.is_file():
        return {
            "channel_slug": channel_slug,
            "disconnected": False,
            "detail": f"No credential file at {path}.",
        }
    target = path.with_name(f"youtube.json.disabled-{int(time.time())}")
    os.chmod(path, 0o600)
    path.rename(target)
    os.chmod(target, 0o600)
    return {
        "channel_slug": channel_slug,
        "disconnected": True,
        "disabled_file": str(target),
        "detail": (
            "Credentials are disabled; publishing now fails safely for this "
            "channel. Revoke the app's access at "
            "https://myaccount.google.com/permissions as well."
        ),
    }
