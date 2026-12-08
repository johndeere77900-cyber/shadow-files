"""Platform configuration loaded from environment variables.

No secrets live in this module or in the repository. Values that are
secret (YouTube refresh tokens, dashboard token) are read from files
or environment at runtime only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from shadow_platform.errors import ConfigurationError

DEFAULT_DATABASE_URL = "sqlite:///shadow_files.db"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_TELEGRAM_DOCUMENT_LIMIT = 50 * 1024 * 1024
DEFAULT_DELIVERY_LINK_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_CLOUDFLARE_LINK_TTL_SECONDS = 7 * 24 * 3600


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer (received {raw!r}).") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be greater than zero.")
    return value


def database_path_from_url(database_url: str) -> Path:
    """Convert a ``sqlite:///`` URL into a filesystem path."""

    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ConfigurationError(
            "Shadow Files currently supports only SQLite database URLs "
            f"(received: {database_url!r})."
        )
    raw = database_url[len(prefix):]
    if not raw:
        raise ConfigurationError("SQLite database path is required.")
    return Path(raw)


@dataclass(frozen=True)
class PlatformConfig:
    """Resolved platform configuration."""

    root: Path
    database_path: Path
    storage_root: Path
    model_root: Path
    credentials_root: Path
    dashboard_host: str
    dashboard_port: int
    offline: bool
    ffmpeg_path: str | None
    tts_voice_model: str | None
    whisper_model: str | None
    dashboard_token: str | None

    # Manual publishing mode. Autonomous YouTube publication is off unless
    # an operator explicitly enables it; completed productions are delivered
    # to Telegram as a publishing package instead.
    autonomous_publishing_enabled: bool = False
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_chat_id: str | None = None
    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE
    telegram_max_document_bytes: int = DEFAULT_TELEGRAM_DOCUMENT_LIMIT
    delivery_link_base_url: str | None = None
    delivery_link_secret: str | None = field(default=None, repr=False)
    delivery_link_ttl_seconds: int = DEFAULT_DELIVERY_LINK_TTL_SECONDS

    # Optional Cloudflare Worker handoff. When both values are present the
    # package is stored in R2 and delivered by the Worker; the Worker holds
    # the Telegram credentials. Without them delivery is direct to Telegram.
    cloudflare_publishing_url: str | None = None
    cloudflare_publishing_secret: str | None = field(default=None, repr=False)
    cloudflare_link_ttl_seconds: int = DEFAULT_CLOUDFLARE_LINK_TTL_SECONDS

    # Optional Cloudflare AI service used by the Telegram assistant.
    ai_service_url: str | None = None
    ai_service_secret: str | None = field(default=None, repr=False)
    ai_service_timeout_seconds: int = 30
    ai_max_history_turns: int = 12
    ai_max_message_chars: int = 4000
    ai_max_response_chars: int = 12000

    @property
    def publishing_mode(self) -> str:
        """'autonomous' or 'manual', derived from the single feature flag."""

        return "autonomous" if self.autonomous_publishing_enabled else "manual"

    @classmethod
    def from_env(cls, root: str | Path | None = None) -> "PlatformConfig":
        base = Path(root) if root is not None else Path(os.getenv("SHADOW_ROOT", "."))
        base = base.resolve()

        database_url = os.getenv("SHADOW_DATABASE_URL", DEFAULT_DATABASE_URL)
        database_path = database_path_from_url(database_url)
        if not database_path.is_absolute():
            database_path = (base / database_path).resolve()

        storage_root = Path(
            os.getenv("SHADOW_STORAGE_ROOT", base / "data" / "storage")
        )
        model_root = Path(
            os.getenv("SHADOW_MODEL_ROOT", base / "models")
        )
        credentials_root = Path(
            os.getenv("SHADOW_CREDENTIALS_ROOT", base / "credentials")
        )

        port_raw = os.getenv("SHADOW_DASHBOARD_PORT", "8787")
        try:
            port = int(port_raw)
        except ValueError as exc:  # pragma: no cover - defensive
            raise ConfigurationError(
                f"SHADOW_DASHBOARD_PORT must be an integer (received {port_raw!r})."
            ) from exc

        return cls(
            root=base,
            database_path=database_path,
            storage_root=storage_root,
            model_root=model_root,
            credentials_root=credentials_root,
            dashboard_host=os.getenv("SHADOW_DASHBOARD_HOST", "127.0.0.1"),
            dashboard_port=port,
            offline=_bool("SHADOW_OFFLINE"),
            ffmpeg_path=os.getenv("SHADOW_FFMPEG") or None,
            tts_voice_model=os.getenv("SHADOW_TTS_VOICE") or None,
            whisper_model=os.getenv("SHADOW_WHISPER_MODEL") or None,
            dashboard_token=os.getenv("SHADOW_DASHBOARD_TOKEN") or None,
            autonomous_publishing_enabled=_bool(
                "YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED"
            ),
            telegram_bot_token=os.getenv("SHADOW_TELEGRAM_BOT_TOKEN") or None,
            telegram_chat_id=(
                os.getenv("SHADOW_TELEGRAM_CHAT_ID")
                or os.getenv("SHADOW_TELEGRAM_AUTHORIZED_CHAT_ID")
                or None
            ),
            telegram_api_base=(
                os.getenv("SHADOW_TELEGRAM_API_BASE")
                or DEFAULT_TELEGRAM_API_BASE
            ),
            telegram_max_document_bytes=_int(
                "SHADOW_TELEGRAM_MAX_DOCUMENT_BYTES",
                DEFAULT_TELEGRAM_DOCUMENT_LIMIT,
            ),
            delivery_link_base_url=os.getenv("SHADOW_DELIVERY_LINK_BASE_URL") or None,
            delivery_link_secret=os.getenv("SHADOW_DELIVERY_LINK_SECRET") or None,
            delivery_link_ttl_seconds=_int(
                "SHADOW_DELIVERY_LINK_TTL_SECONDS",
                DEFAULT_DELIVERY_LINK_TTL_SECONDS,
            ),
            cloudflare_publishing_url=(
                os.getenv("SHADOW_CLOUDFLARE_PUBLISHING_URL") or None
            ),
            cloudflare_publishing_secret=(
                os.getenv("SHADOW_CLOUDFLARE_PUBLISHING_SECRET") or None
            ),
            cloudflare_link_ttl_seconds=_int(
                "SHADOW_CLOUDFLARE_LINK_TTL_SECONDS",
                DEFAULT_CLOUDFLARE_LINK_TTL_SECONDS,
            ),
            ai_service_url=(
                os.getenv("SHADOW_AI_SERVICE_URL")
                or os.getenv("SHADOW_CLOUDFLARE_AI_URL")
                or os.getenv("SHADOW_AI_URL")
                or None
            ),
            ai_service_secret=(
                os.getenv("SHADOW_AI_SERVICE_SECRET")
                or os.getenv("SHADOW_CLOUDFLARE_AI_SECRET")
                or os.getenv("SHADOW_AI_SECRET")
                or None
            ),
            ai_service_timeout_seconds=_int(
                "SHADOW_AI_TIMEOUT_SECONDS", 30
            ),
            ai_max_history_turns=_int("SHADOW_AI_MAX_HISTORY_TURNS", 12),
            ai_max_message_chars=_int("SHADOW_AI_MAX_MESSAGE_CHARS", 4000),
            ai_max_response_chars=_int("SHADOW_AI_MAX_RESPONSE_CHARS", 12000),
        )

    def ensure_directories(self) -> None:
        """Create local storage and model directories if missing."""

        for path in (
            self.database_path.parent,
            self.storage_root,
            self.model_root,
            self.credentials_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
