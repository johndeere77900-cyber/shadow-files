"""Structured timeline model and script-to-timeline planner."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.production.narration import wav_duration
from shadow_platform.scoping import ChannelScope
from shadow_platform.scripting import ScriptRecord

MIN_SCENE_SECONDS = 3.0
SCENE_PADDING_SECONDS = 0.6


@dataclass(frozen=True)
class Scene:
    index: int
    heading: str
    narration: str
    visual_direction: str
    claim_ids: tuple[str, ...]
    duration: float
    image_path: str | None = None
    transition: str = "fade"

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "heading": self.heading,
            "narration": self.narration,
            "visual_direction": self.visual_direction,
            "claim_ids": list(self.claim_ids),
            "duration": round(self.duration, 3),
            "image_path": self.image_path,
            "transition": self.transition,
        }


@dataclass(frozen=True)
class Timeline:
    timeline_id: str
    channel_id: str
    project_id: str
    width: int
    height: int
    fps: int
    scenes: tuple[Scene, ...]
    narration_paths: dict[int, str] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utcnow)

    @property
    def duration_seconds(self) -> float:
        return round(sum(scene.duration for scene in self.scenes), 3)

    def spec(self) -> dict[str, Any]:
        return {
            "version": 1,
            "timeline_id": self.timeline_id,
            "channel_id": self.channel_id,
            "project_id": self.project_id,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "duration_seconds": self.duration_seconds,
            "scenes": [scene.as_dict() for scene in self.scenes],
            "narration": {str(k): v for k, v in self.narration_paths.items()},
        }


class TimelineBuilder:
    """Turn an approved script into a concrete, timed edit plan."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
    ) -> None:
        self._connection = connection
        self.width = width
        self.height = height
        self.fps = fps

    def from_script(
        self,
        scope: ChannelScope,
        script: ScriptRecord,
        *,
        narration_paths: dict[int, str] | None = None,
        images: dict[int, str] | None = None,
    ) -> Timeline:
        narration_paths = narration_paths or {}
        images = images or {}

        scenes: list[Scene] = []
        for raw in script.body["scenes"]:
            index = int(raw["index"])
            narration = str(raw["narration"])
            audio = narration_paths.get(index)
            if audio:
                duration = wav_duration(audio) + SCENE_PADDING_SECONDS
            else:
                duration = float(raw.get("estimated_seconds") or 8)
            duration = max(duration, MIN_SCENE_SECONDS)

            scenes.append(
                Scene(
                    index=index,
                    heading=str(raw["heading"]),
                    narration=narration,
                    visual_direction=str(raw.get("visual_direction", "")),
                    claim_ids=tuple(raw.get("claim_ids") or ()),
                    duration=round(duration, 3),
                    image_path=images.get(index),
                )
            )

        timeline = Timeline(
            timeline_id=str(uuid4()),
            channel_id=scope.channel_id,
            project_id=script.project_id,
            width=self.width,
            height=self.height,
            fps=self.fps,
            scenes=tuple(scenes),
            narration_paths={
                int(index): str(path) for index, path in narration_paths.items()
            },
        )
        self.save(scope, timeline)
        return timeline

    def save(self, scope: ChannelScope, timeline: Timeline) -> None:
        self._connection.execute(
            """
            INSERT INTO timelines (
                timeline_id, channel_id, project_id, spec, duration_seconds,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                timeline.timeline_id,
                scope.channel_id,
                timeline.project_id,
                json.dumps(timeline.spec(), sort_keys=True),
                timeline.duration_seconds,
                iso(timeline.created_at),
            ),
        )
        self._connection.commit()

    def load(self, scope: ChannelScope, timeline_id: str) -> dict[str, Any]:
        row = self._connection.execute(
            "SELECT spec FROM timelines WHERE timeline_id = ? AND channel_id = ?",
            (timeline_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(
                f"Timeline '{timeline_id}' does not exist in this channel."
            )
        return json.loads(row["spec"])

    def latest_for_project(
        self, scope: ChannelScope, project_id: str
    ) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT spec FROM timelines WHERE channel_id = ? AND project_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (scope.channel_id, project_id),
        ).fetchone()
        return json.loads(row["spec"]) if row else None
