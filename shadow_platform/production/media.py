"""FFmpeg probing helpers (no shell interpolation)."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from shadow_platform.capabilities import resolve_ffmpeg
from shadow_platform.config import PlatformConfig
from shadow_platform.errors import CapabilityUnavailable

DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)")
VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?: Video: .*?(\d{2,5})x(\d{2,5})")
FPS_RE = re.compile(r"(\d+(?:\.\d+)?) fps")


@dataclass(frozen=True)
class MediaInfo:
    path: str
    exists: bool
    duration_seconds: float | None
    width: int | None
    height: int | None
    fps: float | None
    has_video: bool
    has_audio: bool
    codec: str | None
    error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def ffmpeg_binary(config: PlatformConfig) -> str:
    binary, _ = resolve_ffmpeg(config)
    if not binary:
        raise CapabilityUnavailable(
            "ffmpeg is not installed; install 'imageio-ffmpeg' (bundled binary) "
            "or set SHADOW_FFMPEG. Shadow Files will not call a paid media "
            "service instead."
        )
    return binary


def probe_media(path: str | Path, config: PlatformConfig) -> MediaInfo:
    """Read real stream information from a media file."""

    target = Path(path)
    if not target.is_file() or target.stat().st_size == 0:
        return MediaInfo(
            path=str(target),
            exists=False,
            duration_seconds=None,
            width=None,
            height=None,
            fps=None,
            has_video=False,
            has_audio=False,
            codec=None,
            error="file missing or empty",
        )

    binary = ffmpeg_binary(config)
    result = subprocess.run(
        [binary, "-hide_banner", "-i", str(target)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stderr

    duration_match = DURATION_RE.search(output)
    duration = None
    if duration_match:
        hours, minutes, seconds = duration_match.groups()
        duration = (
            int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        )

    width = height = None
    video_match = VIDEO_RE.search(output)
    if video_match:
        width, height = int(video_match.group(1)), int(video_match.group(2))

    fps_match = FPS_RE.search(output)
    fps = float(fps_match.group(1)) if fps_match else None

    has_video = "Video:" in output
    has_audio = "Audio:" in output

    codec = None
    codec_match = re.search(r"Video: (\w+)", output)
    if codec_match:
        codec = codec_match.group(1)

    return MediaInfo(
        path=str(target),
        exists=True,
        duration_seconds=duration,
        width=width,
        height=height,
        fps=fps,
        has_video=has_video,
        has_audio=has_audio,
        codec=codec,
    )


def probe_json(path: str | Path, config: PlatformConfig) -> dict:
    """Best-effort ffprobe-style JSON via ffmpeg is unavailable; return info."""

    return probe_media(path, config).as_dict()
