"""Local capability detection.

Shadow Files reports exactly which production capabilities exist on this
machine. A missing capability raises :class:`CapabilityUnavailable`; the
platform never silently reaches for a paid hosted service instead.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from shadow_platform.config import PlatformConfig
from shadow_platform.errors import CapabilityUnavailable


@dataclass(frozen=True)
class Capability:
    name: str
    available: bool
    kind: str
    detail: str
    offline_capable: bool = True

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _which(name: str) -> str | None:
    """Find a binary on PATH or beside the active Python interpreter."""

    explicit = os.getenv("SHADOW_PIPER") if name == "piper" else None
    if explicit and Path(explicit).is_file():
        return explicit

    found = shutil.which(name)
    if found:
        return found

    bin_dir = Path(sys.executable).parent
    for candidate in (bin_dir / name, bin_dir / f"{name}.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_ffmpeg(config: PlatformConfig) -> tuple[str | None, str]:
    """Find ffmpeg: explicit config, bundled imageio build, or PATH."""

    if config.ffmpeg_path and Path(config.ffmpeg_path).is_file():
        return config.ffmpeg_path, "configured SHADOW_FFMPEG"
    try:  # optional dependency, bundled static binary
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe(), "imageio-ffmpeg bundled binary"
    except Exception:  # noqa: BLE001 - absence is a normal state
        pass
    binary = _which("ffmpeg")
    if binary:
        return binary, "system PATH"
    return None, "not installed"


def _try_import(module: str) -> tuple[bool, str]:
    try:
        imported = __import__(module)
        return True, getattr(imported, "__version__", "installed")
    except Exception:  # noqa: BLE001
        return False, "not installed"


def detect_capabilities(
    config: PlatformConfig,
    *,
    probe_network: bool = False,
) -> dict[str, Capability]:
    """Return the capability map for this host."""

    ffmpeg, ffmpeg_detail = resolve_ffmpeg(config)

    pillow, pillow_detail = _try_import("PIL")
    pypdf, pypdf_detail = _try_import("pypdf")

    piper = _which("piper")
    voice_model = config.tts_voice_model
    model_present = bool(voice_model) and Path(str(voice_model)).is_file()

    whisper_bin = _which("whisper") or _which("faster-whisper")
    whisper_model_present = bool(config.whisper_model) and Path(
        str(config.whisper_model)
    ).exists()

    network_available = False
    network_detail = "not probed (offline-first default)"
    if probe_network and not config.offline:
        try:
            socket.setdefaulttimeout(2.0)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.connect(("1.1.1.1", 443))
            network_available = True
            network_detail = "reachable"
        except OSError as exc:
            network_detail = f"unreachable: {exc}"
        finally:
            socket.setdefaulttimeout(None)

    capabilities = {
        "video.render": Capability(
            name="video.render",
            available=ffmpeg is not None,
            kind="media",
            detail=ffmpeg_detail,
        ),
        "video.probe": Capability(
            name="video.probe",
            available=ffmpeg is not None,
            kind="media",
            detail=ffmpeg_detail,
        ),
        "image.compose": Capability(
            name="image.compose",
            available=pillow,
            kind="graphics",
            detail=f"Pillow {pillow_detail}",
        ),
        "document.pdf": Capability(
            name="document.pdf",
            available=pypdf,
            kind="research",
            detail=f"pypdf {pypdf_detail}",
        ),
        "audio.narrate": Capability(
            name="audio.narrate",
            available=bool(piper and model_present),
            kind="voice",
            detail=(
                f"piper at {piper}, model {voice_model}"
                if piper and model_present
                else (
                    "piper binary present but no SHADOW_TTS_VOICE model configured"
                    if piper
                    else "piper not installed (install piper-tts and a voice model)"
                )
            ),
        ),
        "audio.transcribe": Capability(
            name="audio.transcribe",
            available=bool(whisper_bin and whisper_model_present),
            kind="voice",
            detail=(
                f"whisper at {whisper_bin}"
                if whisper_bin
                else "whisper not installed"
            ),
        ),
        "network.online": Capability(
            name="network.online",
            available=network_available,
            kind="connectivity",
            detail=network_detail,
            offline_capable=False,
        ),
        "llm.local": Capability(
            name="llm.local",
            available=False,
            kind="intelligence",
            detail=(
                "no local language model configured; Shadow Files scripting "
                "runs on its deterministic template engine instead"
            ),
        ),
    }
    return capabilities


class CapabilityRegistry:
    """Cached capability view with an explicit requirement check."""

    def __init__(self, capabilities: dict[str, Capability]) -> None:
        self._capabilities = capabilities

    @classmethod
    def detect(cls, config: PlatformConfig, *, probe_network: bool = False) -> "CapabilityRegistry":
        return cls(detect_capabilities(config, probe_network=probe_network))

    def get(self, name: str) -> Capability:
        if name not in self._capabilities:
            raise KeyError(f"Unknown capability: {name}")
        return self._capabilities[name]

    def available(self, name: str) -> bool:
        return self.get(name).available

    def require(self, name: str) -> Capability:
        capability = self.get(name)
        if not capability.available:
            raise CapabilityUnavailable(
                f"Required local capability '{name}' is unavailable: "
                f"{capability.detail}. Shadow Files does not substitute a paid "
                "hosted service for a missing local capability."
            )
        return capability

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return {name: cap.as_dict() for name, cap in self._capabilities.items()}


def run_command(args: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    """Run a local process and capture its output for verification."""

    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
