"""Telegram delivery for manual publishing packages.

Shadow Files produces videos autonomously, but YouTube publication can be
switched off. In that mode a completed production is delivered to the
owner's Telegram chat instead: the video and thumbnail as documents, plus
the complete YouTube metadata as text.

Rules enforced here:

- a delivery is only reported as successful when Telegram answers with
  ``ok: true`` and a concrete ``message_id``;
- the bot token is never printed, logged or embedded in an exception;
- Telegram's document size limit is respected, and an oversized video is
  offered through an expiring, signed download link instead of silently
  failing or pretending it was sent.

The Bot API base URL is configurable so a local Bot API server (or a test
double) can be used without touching the production endpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import mimetypes
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from shadow_platform.config import PlatformConfig
from shadow_platform.db import utcnow
from shadow_platform.errors import PlatformError

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_CLOUD_DOCUMENT_LIMIT = 50 * 1024 * 1024
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_TEXT_LIMIT = 4096
_CHUNK_BYTES = 256 * 1024


class DeliveryError(PlatformError):
    """Raised when a publishing package cannot be delivered."""


@dataclass(frozen=True)
class TelegramSettings:
    """Resolved Telegram delivery settings (never printed as a whole)."""

    bot_token: str
    chat_id: str
    api_base: str = DEFAULT_TELEGRAM_API_BASE
    max_document_bytes: int = TELEGRAM_CLOUD_DOCUMENT_LIMIT

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    @classmethod
    def from_config(cls, config: PlatformConfig) -> "TelegramSettings":
        return cls(
            bot_token=config.telegram_bot_token or "",
            chat_id=config.telegram_chat_id or "",
            api_base=config.telegram_api_base or DEFAULT_TELEGRAM_API_BASE,
            max_document_bytes=config.telegram_max_document_bytes,
        )

    @property
    def description(self) -> str:
        """Safe-to-print description of the configuration state."""

        if self.configured:
            return f"Telegram chat {self.chat_id} via {self.api_base}"
        missing = [
            name
            for name, value in (
                ("SHADOW_TELEGRAM_BOT_TOKEN", self.bot_token),
                ("SHADOW_TELEGRAM_CHAT_ID", self.chat_id),
            )
            if not value
        ]
        return "Telegram delivery is not configured (missing " + ", ".join(missing) + ")"


@dataclass(frozen=True)
class DeliveryReceipt:
    """A confirmed Telegram API result."""

    message_id: int
    kind: str
    file_id: str | None = None
    sent_at: datetime | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "message_id": self.message_id,
            "kind": self.kind,
            "file_id": self.file_id,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
        }


def split_text(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    """Split a long message into Telegram-sized chunks at line boundaries."""

    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks


@dataclass(frozen=True)
class SignedLinkProvider:
    """Expiring, HMAC-signed download links for oversized packages.

    The links are only produced when an operator configures a base URL
    that actually serves the package files (a reverse proxy, static host
    or the operator's own authenticated file server). The signature and
    expiry make the URL access-controlled and revocable by rotating the
    secret.
    """

    base_url: str
    secret: str
    ttl_seconds: int = 7 * 24 * 3600

    @property
    def configured(self) -> bool:
        return bool(self.base_url.strip() and self.secret.strip())

    @classmethod
    def from_config(cls, config: PlatformConfig) -> "SignedLinkProvider | None":
        if not config.delivery_link_base_url or not config.delivery_link_secret:
            return None
        provider = cls(
            base_url=config.delivery_link_base_url,
            secret=config.delivery_link_secret,
            ttl_seconds=config.delivery_link_ttl_seconds,
        )
        return provider if provider.configured else None

    def _signature(self, package_id: str, filename: str, expires: int) -> str:
        message = f"{package_id}:{filename}:{expires}".encode("utf-8")
        return hmac.new(self.secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def link(self, package_id: str, filename: str, *, now: datetime | None = None) -> str:
        expires = int((now or utcnow()).timestamp()) + int(self.ttl_seconds)
        signature = self._signature(package_id, filename, expires)
        query = urllib.parse.urlencode({"expires": expires, "signature": signature})
        return (
            f"{self.base_url.rstrip('/')}/delivery/{package_id}/"
            f"{urllib.parse.quote(filename)}?{query}"
        )

    def verify(
        self,
        package_id: str,
        filename: str,
        *,
        expires: int,
        signature: str,
        now: datetime | None = None,
    ) -> bool:
        if int(expires) < int((now or utcnow()).timestamp()):
            return False
        expected = self._signature(package_id, filename, int(expires))
        return hmac.compare_digest(expected, signature)


class TelegramDelivery:
    """Minimal Telegram Bot API client for package delivery."""

    def __init__(self, settings: TelegramSettings, *, timeout: float = 120.0) -> None:
        if not settings.configured:
            raise DeliveryError(settings.description)
        self._settings = settings
        self._timeout = timeout

    # -- public API ---------------------------------------------------

    def video_within_limit(self, path: str | Path) -> bool:
        return Path(path).stat().st_size <= self._settings.max_document_bytes

    def send_message(self, text: str) -> list[DeliveryReceipt]:
        receipts: list[DeliveryReceipt] = []
        for chunk in split_text(text):
            receipts.append(
                self._api(
                    "sendMessage",
                    {
                        "chat_id": self._settings.chat_id,
                        "text": chunk,
                        "disable_web_page_preview": "true",
                    },
                )
            )
        return receipts

    def send_document(
        self, path: str | Path, *, caption: str = "", filename: str | None = None
    ) -> DeliveryReceipt:
        fields = {"chat_id": self._settings.chat_id}
        if caption:
            fields["caption"] = caption[:TELEGRAM_CAPTION_LIMIT]
        return self._api(
            "sendDocument",
            fields,
            file_field="document",
            file_path=Path(path),
            filename=filename,
        )

    def send_photo(self, path: str | Path, *, caption: str = "") -> DeliveryReceipt:
        fields = {"chat_id": self._settings.chat_id}
        if caption:
            fields["caption"] = caption[:TELEGRAM_CAPTION_LIMIT]
        return self._api(
            "sendPhoto", fields, file_field="photo", file_path=Path(path)
        )

    # -- transport ----------------------------------------------------

    def _api(
        self,
        method: str,
        fields: dict[str, str],
        *,
        file_field: str | None = None,
        file_path: Path | None = None,
        filename: str | None = None,
    ) -> DeliveryReceipt:
        boundary = f"----ShadowFiles{uuid4().hex}"
        segments: list[bytes | tuple[Path, int]] = []
        for name, value in fields.items():
            segments.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        if file_field and file_path is not None:
            size = file_path.stat().st_size
            safe_name = (filename or file_path.name).replace('"', "_")
            content_type = (
                mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            )
            segments.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{file_field}"; '
                    f'filename="{safe_name}"\r\n'
                    f"Content-Type: {content_type}\r\n\r\n"
                ).encode("utf-8")
            )
            segments.append((file_path, size))
            segments.append(b"\r\n")

        segments.append(f"--{boundary}--\r\n".encode("utf-8"))
        length = sum(
            len(segment) if isinstance(segment, bytes) else segment[1]
            for segment in segments
        )

        # The token lives in the URL path only. It must never reach a log,
        # a message or an exception, so errors below name the method only.
        url = urllib.parse.urlsplit(
            f"{self._settings.api_base.rstrip('/')}"
            f"/bot{self._settings.bot_token}/{method}"
        )
        connection_class = (
            http.client.HTTPSConnection
            if url.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_class(url.hostname, url.port, timeout=self._timeout)
        try:
            connection.putrequest("POST", url.path)
            connection.putheader(
                "Content-Type", f"multipart/form-data; boundary={boundary}"
            )
            connection.putheader("Content-Length", str(length))
            connection.endheaders()
            for segment in segments:
                if isinstance(segment, bytes):
                    connection.send(segment)
                    continue
                path, _size = segment
                with path.open("rb") as handle:
                    while True:
                        block = handle.read(_CHUNK_BYTES)
                        if not block:
                            break
                        connection.send(block)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
        except OSError as exc:
            raise DeliveryError(
                f"Telegram {method} request failed ({exc.__class__.__name__})."
            ) from None
        finally:
            connection.close()

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise DeliveryError(
                f"Telegram {method} returned an unreadable response (HTTP {status})."
            ) from None

        if not isinstance(payload, dict) or payload.get("ok") is not True:
            description = ""
            if isinstance(payload, dict):
                description = str(payload.get("description") or "")
            raise DeliveryError(
                f"Telegram {method} was refused (HTTP {status}): "
                f"{description or 'no description'}"
            )

        result = payload.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int):
            raise DeliveryError(
                f"Telegram {method} did not confirm a message id; "
                "delivery is unconfirmed."
            )

        file_id = None
        if isinstance(result, dict):
            for key in ("document", "photo", "video", "audio"):
                value = result.get(key)
                if isinstance(value, dict):
                    file_id = value.get("file_id")
                    break
                if isinstance(value, list) and value and isinstance(value[0], dict):
                    file_id = value[-1].get("file_id")
                    break

        return DeliveryReceipt(
            message_id=message_id,
            kind=method,
            file_id=file_id if isinstance(file_id, str) else None,
            sent_at=utcnow(),
        )
