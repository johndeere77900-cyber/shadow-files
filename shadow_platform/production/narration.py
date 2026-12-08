"""Local voice generation.

Piper is used as the underlying neural TTS engine. Voice models are
installed locally, so narration works offline. When no model is present
the engine raises :class:`CapabilityUnavailable` and reports exactly what
is missing instead of calling a paid voice API.
"""

from __future__ import annotations

import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.config import PlatformConfig
from shadow_platform.errors import CapabilityUnavailable, PlatformError


@dataclass(frozen=True)
class NarrationClip:
    path: Path
    duration_seconds: float
    sample_rate: int
    channels: int
    voice: str


def wav_duration(path: str | Path) -> float:
    with wave.open(str(path), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
        return frames / float(rate) if rate else 0.0


class NarrationEngine:
    def __init__(
        self,
        config: PlatformConfig,
        capabilities: CapabilityRegistry,
    ) -> None:
        self._config = config
        self._capabilities = capabilities

    def available(self) -> bool:
        return self._capabilities.available("audio.narrate")

    def describe(self) -> str:
        return self._capabilities.get("audio.narrate").detail

    def synthesize(
        self,
        text: str,
        output_path: str | Path,
        *,
        voice_model: str | None = None,
    ) -> NarrationClip:
        """Generate speech for one segment using the local Piper model."""

        if not text.strip():
            raise PlatformError("Narration text cannot be empty.")

        model = voice_model or self._config.tts_voice_model
        if not model or not Path(model).is_file():
            raise CapabilityUnavailable(
                "No local voice model is installed. Install piper-tts and point "
                "SHADOW_TTS_VOICE at a .onnx voice model to enable offline "
                "narration. " + self.describe()
            )

        from shadow_platform.capabilities import _which

        binary = _which("piper")
        if not binary:
            raise CapabilityUnavailable(
                "piper is not installed on PATH; install piper-tts for offline "
                "narration."
            )

        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)

        result = subprocess.run(
            [binary, "--model", str(model), "--output_file", str(output)],
            input=text,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if result.returncode != 0 or not output.is_file():
            raise PlatformError(
                "Local narration failed: "
                + (result.stderr.strip() or "piper produced no output")
            )

        with wave.open(str(output), "rb") as handle:
            rate = handle.getframerate()
            channels = handle.getnchannels()
            frames = handle.getnframes()

        return NarrationClip(
            path=output,
            duration_seconds=frames / float(rate) if rate else 0.0,
            sample_rate=rate,
            channels=channels,
            voice=Path(model).stem,
        )

    def capability(self) -> dict:
        return self._capabilities.get("audio.narrate").as_dict()
