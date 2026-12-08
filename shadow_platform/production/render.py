"""Video rendering through a local FFmpeg process.

Shadow Files owns the timeline, the scene cards, the audio assembly and
the verification. FFmpeg is only the codec/container engine underneath.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.config import PlatformConfig
from shadow_platform.errors import CapabilityUnavailable, PlatformError
from shadow_platform.production.media import ffmpeg_binary, probe_media
from shadow_platform.production.timeline import Timeline


@dataclass(frozen=True)
class RenderResult:
    ok: bool
    output_path: str | None
    duration_seconds: float | None
    width: int | None
    height: int | None
    has_audio: bool
    stages: tuple[str, ...]
    error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _run(args: list[str], *, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()[-8:]
        raise PlatformError("ffmpeg failed: " + " | ".join(tail))
    return result


class VideoRenderer:
    def __init__(
        self,
        config: PlatformConfig,
        capabilities: CapabilityRegistry,
    ) -> None:
        self._config = config
        self._capabilities = capabilities

    def render(
        self,
        timeline: Timeline,
        output_path: str | Path,
        *,
        work_dir: str | Path | None = None,
        thumbnail: str | None = None,
        subtitle_path: str | None = None,
    ) -> RenderResult:
        self._capabilities.require("video.render")
        binary = ffmpeg_binary(self._config)

        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(work_dir) if work_dir else output.parent / f".build-{timeline.timeline_id}"
        staging.mkdir(parents=True, exist_ok=True)

        stages: list[str] = []
        frames = self._prepare_frames(timeline, staging)
        stages.append(f"frames:{len(frames)}")

        audio_path, audio_stages = self._assemble_audio(timeline, staging, binary)
        stages.extend(audio_stages)

        video_list = staging / "video.txt"
        video_list.write_text(
            "".join(
                f"file '{frame.as_posix()}'\nduration {scene.duration:.3f}\n"
                for frame, scene in zip(frames, timeline.scenes)
            )
            + f"file '{frames[-1].as_posix()}'\n",
            encoding="utf-8",
        )

        args = [
            binary,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(video_list),
        ]
        if audio_path is not None:
            args += ["-i", str(audio_path)]

        args += [
            "-vf",
            f"fps={timeline.fps},format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            "-t",
            f"{timeline.duration_seconds:.3f}",
            str(output),
        ]
        if audio_path is None:
            args = [arg for arg in args if arg not in ("-c:a", "aac", "-b:a", "160k")]

        _run(args)
        stages.append("mux")

        info = probe_media(output, self._config)
        if not info.exists or info.duration_seconds is None:
            return RenderResult(
                ok=False,
                output_path=str(output) if info.exists else None,
                duration_seconds=info.duration_seconds,
                width=info.width,
                height=info.height,
                has_audio=info.has_audio,
                stages=tuple(stages),
                error="rendered file could not be probed",
            )

        return RenderResult(
            ok=True,
            output_path=str(output),
            duration_seconds=info.duration_seconds,
            width=info.width,
            height=info.height,
            has_audio=info.has_audio,
            stages=tuple(stages),
        )

    # -- frames -------------------------------------------------------

    def _prepare_frames(self, timeline: Timeline, staging: Path) -> list[Path]:
        from shadow_platform.production import cards

        frames: list[Path] = []
        for scene in timeline.scenes:
            target = staging / f"scene-{scene.index:03d}.png"
            if scene.image_path and Path(scene.image_path).is_file():
                cards.fit_image(
                    Path(scene.image_path),
                    target,
                    timeline.width,
                    timeline.height,
                    overlay_heading=scene.heading,
                    capabilities=self._capabilities,
                )
            else:
                cards.render_scene_card(
                    target,
                    width=timeline.width,
                    height=timeline.height,
                    heading=scene.heading,
                    body=scene.narration,
                    index=scene.index,
                    capabilities=self._capabilities,
                )
            frames.append(target)
        if not frames:
            raise PlatformError("Timeline contains no scenes to render.")
        return frames

    # -- audio --------------------------------------------------------

    def _assemble_audio(
        self,
        timeline: Timeline,
        staging: Path,
        binary: str,
    ) -> tuple[Path | None, list[str]]:
        segments: list[Path] = []
        stages: list[str] = []

        for scene in timeline.scenes:
            segment = staging / f"audio-{scene.index:03d}.wav"
            narration = timeline.narration_paths.get(scene.index)
            if narration and Path(narration).is_file():
                _run(
                    [
                        binary,
                        "-y",
                        "-i",
                        str(narration),
                        "-af",
                        "aresample=48000,apad",
                        "-t",
                        f"{scene.duration:.3f}",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        str(segment),
                    ]
                )
            else:
                _run(
                    [
                        binary,
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "anullsrc=r=48000:cl=mono",
                        "-t",
                        f"{scene.duration:.3f}",
                        "-c:a",
                        "pcm_s16le",
                        str(segment),
                    ]
                )
            segments.append(segment)

        stages.append(f"audio_segments:{len(segments)}")

        audio_list = staging / "audio.txt"
        audio_list.write_text(
            "".join(f"file '{segment.as_posix()}'\n" for segment in segments),
            encoding="utf-8",
        )
        merged = staging / "narration.wav"
        _run(
            [
                binary,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(audio_list),
                "-c:a",
                "pcm_s16le",
                str(merged),
            ]
        )
        stages.append("audio_mux")
        return merged, stages
