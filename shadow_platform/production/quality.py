"""Production quality control against real rendered output.

Every check inspects an artefact (a file, a probe result, a timeline, a
subtitle track) rather than a promise. A FAIL blocks publication; a
WARNING is surfaced but does not block by itself.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.config import PlatformConfig
from shadow_platform.db import iso, utcnow
from shadow_platform.production.media import ffmpeg_binary, probe_media
from shadow_platform.production.subtitles import SubtitleEngine
from shadow_platform.production.timeline import Timeline

PASS = "PASS"
WARNING = "WARNING"
FAIL = "FAIL"

MIN_WIDTH = 1280
MIN_HEIGHT = 720


@dataclass(frozen=True)
class QualityCheck:
    name: str
    status: str
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class QualityReport:
    overall: str
    checks: tuple[QualityCheck, ...]
    generated_at: datetime = field(default_factory=utcnow)

    def as_dict(self) -> dict[str, Any]:
        return {
            "overall": self.overall,
            "generated_at": iso(self.generated_at),
            "checks": [check.as_dict() for check in self.checks],
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True)


def _worst(statuses: list[str]) -> str:
    if FAIL in statuses:
        return FAIL
    if WARNING in statuses:
        return WARNING
    return PASS


class QualityController:
    def __init__(
        self,
        config: PlatformConfig,
        capabilities: CapabilityRegistry,
        connection=None,
    ) -> None:
        self._config = config
        self._capabilities = capabilities
        self._connection = connection

    def run(
        self,
        *,
        video_path: str | Path,
        timeline: Timeline,
        subtitle_path: str | Path | None = None,
        thumbnail_path: str | Path | None = None,
        traceability: dict[str, Any] | None = None,
        asset_licences: dict[str, str] | None = None,
        narration_expected: bool = True,
    ) -> QualityReport:
        checks: list[QualityCheck] = []
        video = Path(video_path)

        checks.append(self._integrity(video))
        probe = probe_media(video, self._config) if video.is_file() else None

        checks.extend(self._technical(probe, timeline))
        checks.append(self._black_frames(video) if probe and probe.exists else QualityCheck(
            "frames.black_screens", FAIL, "video missing; frames cannot be inspected"
        ))

        if narration_expected and timeline.narration_paths:
            checks.append(
                QualityCheck(
                    "audio.narration",
                    PASS if (probe and probe.has_audio) else FAIL,
                    "narration track present" if probe and probe.has_audio
                    else "narration was planned but the render has no audio stream",
                )
            )
        elif probe and probe.has_audio:
            # The renderer always writes an audio stream, using a silent
            # placeholder when no narration audio exists. An audio stream is
            # therefore not proof of speech, and this check says so.
            checks.append(
                QualityCheck(
                    "audio.presence",
                    PASS,
                    "audio stream present, but no narration audio was supplied: "
                    "the stream is the renderer's silent placeholder and does "
                    "not prove speech",
                )
            )
        else:
            checks.append(
                QualityCheck(
                    "audio.presence",
                    WARNING,
                    "no narration and no audio stream: silent video (not a failure "
                    "for silent formats, so it is reported as a warning)",
                )
            )

        checks.append(self._audio_quality(probe))

        if subtitle_path is not None:
            validation = SubtitleEngine().validate(timeline, subtitle_path)
            checks.append(
                QualityCheck(
                    "subtitles.sync",
                    PASS if validation.get("valid") else FAIL,
                    json.dumps(validation, sort_keys=True),
                )
            )
        else:
            checks.append(
                QualityCheck(
                    "subtitles.sync", WARNING, "no subtitle file was supplied"
                )
            )

        checks.append(self._thumbnail(thumbnail_path))
        checks.extend(self._branding(thumbnail_path, timeline))
        checks.append(self._traceability(traceability))
        checks.append(self._licences(asset_licences))
        checks.append(self._scene_completeness(timeline))

        overall = _worst([check.status for check in checks])
        return QualityReport(overall=overall, checks=tuple(checks))

    # -- checks -------------------------------------------------------

    def _integrity(self, video: Path) -> QualityCheck:
        if not video.is_file():
            return QualityCheck("file.integrity", FAIL, f"missing file: {video}")
        size = video.stat().st_size
        if size < 10_000:
            return QualityCheck(
                "file.integrity", FAIL, f"file is only {size} bytes; render incomplete"
            )
        return QualityCheck("file.integrity", PASS, f"{size} bytes")

    def _technical(self, probe, timeline: Timeline) -> list[QualityCheck]:
        if probe is None or not probe.exists:
            return [
                QualityCheck("video.probe", FAIL, "media could not be probed"),
                QualityCheck("video.resolution", FAIL, "no stream information"),
                QualityCheck("video.duration", FAIL, "no duration available"),
            ]

        if not probe.has_video or probe.duration_seconds is None:
            return [
                QualityCheck(
                    "video.probe",
                    FAIL,
                    f"no decodable video stream (codec={probe.codec}, "
                    f"duration={probe.duration_seconds})",
                ),
                QualityCheck("video.resolution", FAIL, "no stream information"),
                QualityCheck("video.duration", FAIL, "no duration available"),
            ]

        checks = [QualityCheck("video.probe", PASS, f"codec={probe.codec}")]

        width, height = probe.width or 0, probe.height or 0
        resolution_ok = width >= MIN_WIDTH and height >= MIN_HEIGHT
        checks.append(
            QualityCheck(
                "video.resolution",
                PASS if resolution_ok else FAIL,
                f"{width}x{height} (minimum {MIN_WIDTH}x{MIN_HEIGHT})",
            )
        )

        expected = timeline.duration_seconds
        actual = probe.duration_seconds or 0.0
        drift = abs(actual - expected)
        tolerance = max(1.0, expected * 0.05)
        checks.append(
            QualityCheck(
                "video.duration",
                PASS if drift <= tolerance else FAIL,
                f"rendered {actual:.2f}s vs planned {expected:.2f}s "
                f"(drift {drift:.2f}s, tolerance {tolerance:.2f}s)",
            )
        )

        checks.append(
            QualityCheck(
                "video.frame_rate",
                PASS if probe.fps else WARNING,
                f"{probe.fps or 'unknown'} fps (timeline {timeline.fps} fps)",
            )
        )
        return checks

    def _black_frames(self, video: Path) -> QualityCheck:
        binary = ffmpeg_binary(self._config)
        result = subprocess.run(
            [
                binary,
                "-hide_banner",
                "-i",
                str(video),
                "-vf",
                "blackdetect=d=0.5:pix_th=0.03",
                "-an",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        detected = re.findall(
            r"black_start:([\d.]+) black_end:([\d.]+) black_duration:([\d.]+)",
            result.stderr,
        )
        total_black = sum(float(duration) for _, _, duration in detected)
        if not detected:
            return QualityCheck("frames.black_screens", PASS, "no black segments detected")
        if total_black > 5.0:
            return QualityCheck(
                "frames.black_screens",
                FAIL,
                f"{len(detected)} black segments totalling {total_black:.1f}s",
            )
        return QualityCheck(
            "frames.black_screens",
            WARNING,
            f"{len(detected)} short black segment(s) totalling {total_black:.1f}s",
        )

    def _audio_quality(self, probe) -> QualityCheck:
        if probe is None or not probe.exists:
            return QualityCheck("audio.quality", FAIL, "no media to inspect")
        if not probe.has_audio:
            return QualityCheck("audio.quality", WARNING, "no audio stream")
        return QualityCheck(
            "audio.quality",
            PASS,
            "audio stream decoded; loudness measurement requires a loudness "
            "model and is not claimed here",
        )

    def _thumbnail(self, thumbnail_path: str | Path | None) -> QualityCheck:
        if thumbnail_path is None:
            return QualityCheck("thumbnail.present", FAIL, "no thumbnail supplied")
        path = Path(thumbnail_path)
        if not path.is_file():
            return QualityCheck("thumbnail.present", FAIL, f"missing: {path}")
        if self._capabilities.available("image.compose"):
            from PIL import Image

            with Image.open(path) as image:
                width, height = image.size
            ok = width >= 1280 and height >= 720
            ratio = round(width / height, 3) if height else 0
            if not ok:
                return QualityCheck(
                    "thumbnail.present", FAIL, f"{width}x{height} is below 1280x720"
                )
            if abs(ratio - 16 / 9) > 0.02:
                return QualityCheck(
                    "thumbnail.present", WARNING, f"aspect ratio {ratio} is not 16:9"
                )
        return QualityCheck("thumbnail.present", PASS, str(path))

    def _branding(self, thumbnail_path, timeline: Timeline) -> list[QualityCheck]:
        checks: list[QualityCheck] = []
        if thumbnail_path is None or not Path(thumbnail_path).is_file():
            return [QualityCheck("branding.thumbnail", WARNING, "no thumbnail to inspect")]

        if not self._capabilities.available("image.compose"):
            return [
                QualityCheck(
                    "branding.thumbnail",
                    WARNING,
                    "Pillow unavailable; branded thumbnail could not be inspected",
                )
            ]

        from PIL import Image

        from shadow_platform.production.thumbnails import (
            MIN_CONTRAST,
            _hex_to_rgb,
            contrast_ratio,
        )

        branding = self._branding_colors(timeline.channel_id)
        with Image.open(thumbnail_path) as image:
            grey = image.convert("L")
            low, high = grey.getextrema()
            background = image.convert("RGB").getpixel((2, 2))
        best = contrast_ratio((low, low, low), (high, high, high))
        checks.append(
            QualityCheck(
                "branding.thumbnail_contrast",
                PASS if best >= MIN_CONTRAST else FAIL,
                f"text/background luminance contrast {best}:1 "
                f"(minimum {MIN_CONTRAST}:1)",
            )
        )

        if branding:
            with Image.open(thumbnail_path) as image:
                sample = image.convert("RGB").resize((40, 24))
                pixels = list(sample.getdata())
            primary = _hex_to_rgb(branding[0])
            secondary = _hex_to_rgb(branding[1])

            def distance(colour: tuple[int, int, int]) -> int:
                return min(
                    sum(abs(a - b) for a, b in zip(colour, primary)),
                    sum(abs(a - b) for a, b in zip(colour, secondary)),
                )

            closest = min(distance(pixel) for pixel in pixels)
            checks.append(
                QualityCheck(
                    "branding.palette",
                    PASS if closest <= 60 else WARNING,
                    f"closest thumbnail colour to the channel palette is off by "
                    f"{closest}",
                )
            )
        return checks

    def _branding_colors(self, channel_id: str) -> tuple[str, str] | None:
        """Read the channel palette from the platform database if available."""

        if self._connection is None:
            return None
        row = self._connection.execute(
            "SELECT primary_color, secondary_color FROM channel_branding "
            "WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        if row is None:
            return None
        return row["primary_color"], row["secondary_color"]

    def _traceability(self, traceability: dict[str, Any] | None) -> QualityCheck:
        if traceability is None:
            return QualityCheck(
                "script.traceability",
                FAIL,
                "no script-source traceability supplied",
            )
        if not traceability.get("supported"):
            return QualityCheck(
                "script.traceability",
                FAIL,
                f"claims are not fully traceable: {json.dumps(traceability, sort_keys=True)}",
            )
        return QualityCheck(
            "script.traceability",
            PASS,
            f"{traceability.get('claims_linked')} claims linked to script scenes",
        )

    def _licences(self, asset_licences: dict[str, str] | None) -> QualityCheck:
        if not asset_licences:
            return QualityCheck(
                "assets.licences", PASS, "no external assets used in this render"
            )
        unknown = [name for name, licence in asset_licences.items() if licence == "UNKNOWN"]
        if unknown:
            return QualityCheck(
                "assets.licences",
                WARNING,
                f"licence unclear for: {', '.join(sorted(unknown))}",
            )
        return QualityCheck(
            "assets.licences", PASS, f"{len(asset_licences)} assets carry licences"
        )

    def _scene_completeness(self, timeline: Timeline) -> QualityCheck:
        if not timeline.scenes:
            return QualityCheck("scenes.complete", FAIL, "timeline has no scenes")
        empty = [scene.index for scene in timeline.scenes if not scene.narration.strip()]
        if empty:
            return QualityCheck(
                "scenes.complete", FAIL, f"empty narration in scenes {empty}"
            )
        return QualityCheck(
            "scenes.complete", PASS, f"{len(timeline.scenes)} scenes have narration"
        )
