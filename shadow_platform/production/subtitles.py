"""Subtitle generation with explicit timing.

Timings are derived from the same timeline used to render the video, so
captions cannot drift away from the narration that produced them.
Alignment against an existing audio track can be refined later with a
local Whisper model when one is installed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from shadow_platform.errors import PlatformError
from shadow_platform.production.timeline import Timeline

MAX_WORDS_PER_CAPTION = 12


@dataclass(frozen=True)
class Caption:
    index: int
    start: float
    end: float
    text: str


def _format_timestamp(seconds: float) -> str:
    if seconds < 0:
        raise PlatformError("Subtitle timestamps cannot be negative.")
    millis = int(round(seconds * 1000))
    hours, remainder = divmod(millis, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, ms = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _chunk(text: str, limit: int = MAX_WORDS_PER_CAPTION) -> list[str]:
    words = re.findall(r"\S+", text)
    return [
        " ".join(words[index:index + limit])
        for index in range(0, len(words), limit)
    ] or [""]


class SubtitleEngine:
    def build_captions(self, timeline: Timeline) -> list[Caption]:
        captions: list[Caption] = []
        clock = 0.0
        counter = 1

        for scene in timeline.scenes:
            chunks = _chunk(scene.narration)
            total_words = sum(len(chunk.split()) for chunk in chunks) or 1
            cursor = clock
            for chunk in chunks:
                share = (len(chunk.split()) / total_words) * scene.duration
                end = min(cursor + share, clock + scene.duration)
                captions.append(
                    Caption(
                        index=counter,
                        start=round(cursor, 3),
                        end=round(end, 3),
                        text=chunk,
                    )
                )
                cursor = end
                counter += 1
            clock += scene.duration

        return captions

    def write_srt(self, timeline: Timeline, output_path: str | Path) -> Path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        blocks = []
        for caption in self.build_captions(timeline):
            blocks.append(
                f"{caption.index}\n"
                f"{_format_timestamp(caption.start)} --> "
                f"{_format_timestamp(caption.end)}\n"
                f"{caption.text}\n"
            )
        path.write_text("\n".join(blocks), encoding="utf-8")
        return path

    def write_vtt(self, timeline: Timeline, output_path: str | Path) -> Path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["WEBVTT", ""]
        for caption in self.build_captions(timeline):
            start = _format_timestamp(caption.start).replace(",", ".")
            end = _format_timestamp(caption.end).replace(",", ".")
            lines.append(f"{start} --> {end}")
            lines.append(caption.text)
            lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def validate(self, timeline: Timeline, srt_path: str | Path) -> dict:
        """Check that captions stay inside the rendered duration."""

        path = Path(srt_path)
        if not path.is_file():
            return {"valid": False, "error": "subtitle file missing"}

        text = path.read_text(encoding="utf-8")
        times = re.findall(
            r"(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2}):(\d{2}):(\d{2}),(\d{3})",
            text,
        )
        if not times:
            return {"valid": False, "error": "no caption timings found"}

        def seconds(groups: tuple[str, ...]) -> float:
            h, m, s, ms = (int(value) for value in groups)
            return h * 3600 + m * 60 + s + ms / 1000.0

        previous_end = -1.0
        last_end = 0.0
        overlaps = 0
        for start_groups, end_groups in (
            (entry[:4], entry[4:]) for entry in times
        ):
            start = seconds(start_groups)
            end = seconds(end_groups)
            if end < start:
                return {"valid": False, "error": "caption ends before it starts"}
            if start < previous_end - 0.01:
                overlaps += 1
            previous_end = end
            last_end = max(last_end, end)

        duration = timeline.duration_seconds
        drift = round(last_end - duration, 3)

        return {
            "valid": overlaps == 0 and last_end <= duration + 0.5,
            "captions": len(times),
            "last_caption_end": round(last_end, 3),
            "timeline_duration": duration,
            "drift_seconds": drift,
            "overlaps": overlaps,
        }
