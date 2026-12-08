"""Platform configuration loaded from environment variables.

No secrets live in this module or in the repository. Values that are
secret (YouTube refresh tokens, dashboard token) are read from files
or environment at runtime only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from shadow_platform.errors import ConfigurationError

DEFAULT_DATABASE_URL = "sqlite:///shadow_files.db"


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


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
