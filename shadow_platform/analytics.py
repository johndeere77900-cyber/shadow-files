"""Analytics retention and growth intelligence.

Metrics are stored exactly as collected, with their definition, source
and collection time. Nothing is extrapolated. Growth analysis reports
sample sizes and refuses to call a correlation a cause.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.scoping import ChannelScope

METRIC_DEFINITIONS = {
    "views": "YouTube Data/Analytics views for the reporting window.",
    "impressions": "Thumbnail impressions reported by YouTube Analytics.",
    "impressions_ctr": "Impression click-through rate, as a fraction (0-1).",
    "watch_time_minutes": "Estimated minutes watched in the window.",
    "average_view_duration": "Average view duration in seconds.",
    "average_view_percentage": "Average percentage of video watched (0-1).",
    "subscribers_gained": "Net subscriber change attributed to the video.",
    "likes": "Like count reported by YouTube.",
    "comments": "Comment count reported by YouTube.",
}


@dataclass(frozen=True)
class MetricPoint:
    metric: str
    value: float
    collected_at: datetime
    definition: str = ""


class AnalyticsRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def record(
        self,
        scope: ChannelScope,
        *,
        video_id: str,
        metric: str,
        value: float,
        source: str,
        collected_at: datetime | None = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
        definition: str | None = None,
    ) -> None:
        if metric not in METRIC_DEFINITIONS:
            raise PlatformError(
                f"Unknown metric '{metric}'. Known: {', '.join(sorted(METRIC_DEFINITIONS))}"
            )
        when = collected_at or utcnow()
        self._connection.execute(
            """
            INSERT OR REPLACE INTO analytics_metrics (
                metric_id, channel_id, video_id, metric, value, collected_at,
                window_start, window_end, definition, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                scope.channel_id,
                video_id,
                metric,
                float(value),
                iso(when),
                iso(window_start) if window_start else None,
                iso(window_end) if window_end else None,
                definition or METRIC_DEFINITIONS[metric],
                source,
            ),
        )
        self._connection.commit()

    def ingest_youtube_rows(
        self,
        scope: ChannelScope,
        rows: list[dict[str, Any]],
        *,
        collected_at: datetime | None = None,
    ) -> int:
        """Map YouTube Analytics API rows into stored metrics."""

        mapping = {
            "views": "views",
            "estimatedMinutesWatched": "watch_time_minutes",
            "averageViewDuration": "average_view_duration",
            "likes": "likes",
            "comments": "comments",
            "subscribersGained": "subscribers_gained",
            "impressions": "impressions",
            "impressionsCtr": "impressions_ctr",
        }
        stored = 0
        for row in rows:
            video_id = row.get("video")
            if not video_id:
                continue
            for external, metric in mapping.items():
                if external in row and row[external] is not None:
                    self.record(
                        scope,
                        video_id=video_id,
                        metric=metric,
                        value=float(row[external]),
                        source="youtube-analytics-api",
                        collected_at=collected_at,
                    )
                    stored += 1
        return stored

    def latest(self, scope: ChannelScope, video_id: str) -> dict[str, MetricPoint]:
        rows = self._connection.execute(
            "SELECT * FROM analytics_metrics WHERE channel_id = ? AND video_id = ? "
            "ORDER BY collected_at ASC",
            (scope.channel_id, video_id),
        ).fetchall()
        latest: dict[str, MetricPoint] = {}
        for row in rows:
            latest[row["metric"]] = MetricPoint(
                metric=row["metric"],
                value=float(row["value"]),
                collected_at=datetime.fromisoformat(row["collected_at"]),
                definition=row["definition"],
            )
        return latest

    def videos(self, scope: ChannelScope) -> list[str]:
        rows = self._connection.execute(
            "SELECT DISTINCT video_id FROM analytics_metrics WHERE channel_id = ? "
            "ORDER BY video_id",
            (scope.channel_id,),
        ).fetchall()
        return [row["video_id"] for row in rows]

    def history(
        self, scope: ChannelScope, metric: str | None = None, limit: int = 500
    ) -> list[dict[str, Any]]:
        clause = " AND metric = ?" if metric else ""
        params: list[Any] = [scope.channel_id]
        if metric:
            params.append(metric)
        params.append(limit)
        rows = self._connection.execute(
            f"SELECT * FROM analytics_metrics WHERE channel_id = ?{clause} "
            "ORDER BY collected_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [
            {
                "video_id": row["video_id"],
                "metric": row["metric"],
                "value": row["value"],
                "collected_at": row["collected_at"],
                "window_start": row["window_start"],
                "window_end": row["window_end"],
                "definition": row["definition"],
                "source": row["source"],
            }
            for row in rows
        ]


class GrowthIntelligence:
    """Turns retained metrics into evidence-bounded observations."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.analytics = AnalyticsRepository(connection)

    def performance_report(self, scope: ChannelScope) -> dict[str, Any]:
        videos = self.analytics.videos(scope)
        rows: list[dict[str, Any]] = []
        for video_id in videos:
            latest = self.analytics.latest(scope, video_id)
            rows.append(
                {
                    "video_id": video_id,
                    "metrics": {
                        metric: {
                            "value": point.value,
                            "collected_at": point.collected_at.isoformat(),
                            "definition": point.definition,
                        }
                        for metric, point in latest.items()
                    },
                }
            )

        formats = self._format_performance(scope)
        return {
            "channel_id": scope.channel_id,
            "videos_measured": len(rows),
            "videos": sorted(
                rows,
                key=lambda item: item["metrics"].get("views", {}).get("value", 0),
                reverse=True,
            ),
            "formats": formats["formats"],
            "observations": formats["observations"],
            "limits": (
                "Metrics are only what was collected. Small samples, changing "
                "audiences and YouTube's own distribution mean none of this "
                "proves causation."
            ),
        }

    def _format_performance(self, scope: ChannelScope) -> dict[str, Any]:
        rows = self._connection.execute(
            """
            SELECT s.format AS format,
                   a.video_id AS video_id,
                   a.metric AS metric,
                   a.value AS value
            FROM analytics_metrics a
            JOIN publications p ON p.youtube_video_id = a.video_id
                AND p.channel_id = a.channel_id
            JOIN scripts s ON s.project_id = p.project_id
                AND s.channel_id = p.channel_id
            WHERE a.channel_id = ?
            """,
            (scope.channel_id,),
        ).fetchall()

        buckets: dict[str, dict[str, list[float]]] = {}
        for row in rows:
            buckets.setdefault(row["format"], {}).setdefault(row["metric"], []).append(
                float(row["value"])
            )

        formats: dict[str, Any] = {}
        observations: list[str] = []
        for fmt, metrics in sorted(buckets.items()):
            views = metrics.get("views", [])
            formats[fmt] = {
                "videos": len({row["video_id"] for row in rows if row["format"] == fmt}),
                "average_views": round(sum(views) / len(views), 1) if views else None,
                "metrics_present": sorted(metrics),
            }
            if len(views) >= 3:
                observations.append(
                    f"Format '{fmt}' has {len(views)} measured videos averaging "
                    f"{sum(views) / len(views):.0f} views."
                )

        if not rows:
            observations.append(
                "No published video has collected analytics yet; no format "
                "comparison is possible."
            )
        else:
            observations.append(
                "Comparisons use only videos with collected analytics; formats "
                "with fewer than three measured videos are not compared."
            )
        return {"formats": formats, "observations": observations}

    def suggestions(self, scope: ChannelScope) -> list[dict[str, Any]]:
        report = self.performance_report(scope)
        suggestions: list[dict[str, Any]] = []
        measured = report["videos_measured"]
        if measured == 0:
            return [
                {
                    "suggestion": "Collect analytics for published videos before "
                    "changing strategy.",
                    "confidence": "none",
                    "reason": "No measured videos exist for this channel.",
                }
            ]

        retention = []
        for video in report["videos"]:
            point = video["metrics"].get("average_view_percentage")
            if point:
                retention.append(point["value"])
        if len(retention) >= 3:
            average = sum(retention) / len(retention)
            suggestions.append(
                {
                    "suggestion": (
                        "Test a shorter cold open: average watched share is "
                        f"{average:.0%} across {len(retention)} measured videos."
                    ),
                    "confidence": "low",
                    "reason": (
                        "Retention varies with topic, thumbnail and audience mix; "
                        "this is a pattern, not a proven cause."
                    ),
                }
            )
        return suggestions
