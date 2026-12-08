"""Channel trend intelligence backed by recorded observations.

Nothing here invents measurements. Every score is computed from rows in
``trend_observations`` and reports how old the underlying data is, so an
operator can tell a fresh online snapshot from a stale offline one.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.scoping import ChannelScope

SIGNALS = (
    "search_interest",
    "youtube_views",
    "youtube_engagement",
    "competitor_uploads",
    "editorial_interest",
)

FRESH_HOURS = 72
STALE_HOURS = 24 * 14


@dataclass(frozen=True)
class Observation:
    observation_id: str
    channel_id: str
    topic: str
    signal: str
    value: float
    observed_at: datetime
    source: str
    meta: dict[str, Any]


@dataclass(frozen=True)
class TopicOpportunity:
    topic: str
    score: float | None
    signals: dict[str, float]
    latest_observed_at: datetime | None
    freshness_hours: float | None
    freshness: str


class TrendIntelligence:
    """Record and analyse trend observations per channel."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def record(
        self,
        scope: ChannelScope,
        *,
        topic: str,
        signal: str,
        value: float,
        source: str,
        observed_at: datetime | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Observation:
        import json

        if not topic.strip():
            raise PlatformError("Trend topic is required.")
        if signal not in SIGNALS:
            raise PlatformError(
                f"Unknown trend signal '{signal}'. Known: {', '.join(SIGNALS)}"
            )
        if not source.strip():
            raise PlatformError(
                "Trend source is required: a measurement without provenance "
                "is not a trend."
            )

        observation_id = str(uuid4())
        observed = observed_at or utcnow()
        self._connection.execute(
            """
            INSERT INTO trend_observations (
                observation_id, channel_id, topic, signal, value, observed_at,
                source, meta
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                observation_id,
                scope.channel_id,
                topic.strip(),
                signal,
                float(value),
                iso(observed),
                source.strip(),
                json.dumps(meta or {}, sort_keys=True),
            ),
        )
        self._connection.commit()
        return Observation(
            observation_id=observation_id,
            channel_id=scope.channel_id,
            topic=topic.strip(),
            signal=signal,
            value=float(value),
            observed_at=observed,
            source=source.strip(),
            meta=meta or {},
        )

    def topics(self, scope: ChannelScope) -> list[str]:
        rows = self._connection.execute(
            "SELECT DISTINCT topic FROM trend_observations WHERE channel_id = ? "
            "ORDER BY topic",
            (scope.channel_id,),
        ).fetchall()
        return [row["topic"] for row in rows]

    def latest_for_topic(self, scope: ChannelScope, topic: str) -> dict[str, Observation]:
        rows = self._connection.execute(
            "SELECT * FROM trend_observations WHERE channel_id = ? AND topic = ? "
            "ORDER BY observed_at ASC",
            (scope.channel_id, topic),
        ).fetchall()
        latest: dict[str, Observation] = {}
        for row in rows:
            latest[row["signal"]] = _row_to_observation(row)
        return latest

    def opportunity(self, scope: ChannelScope, topic: str) -> TopicOpportunity:
        latest = self.latest_for_topic(scope, topic)
        if not latest:
            return TopicOpportunity(
                topic=topic,
                score=None,
                signals={},
                latest_observed_at=None,
                freshness_hours=None,
                freshness="NO_DATA",
            )

        now = utcnow()
        scores: list[float] = []
        weights = {
            "search_interest": 0.35,
            "youtube_views": 0.3,
            "youtube_engagement": 0.2,
            "competitor_uploads": -0.1,
            "editorial_interest": 0.25,
        }

        for signal, observation in latest.items():
            weight = weights.get(signal, 0.05)
            # log-scaled magnitude keeps large view counts from dominating
            magnitude = math.log1p(max(observation.value, 0.0))
            scores.append(magnitude * weight)

        newest = max(obs.observed_at for obs in latest.values())
        age_hours = max((now - newest).total_seconds() / 3600.0, 0.0)

        if age_hours <= FRESH_HOURS:
            freshness = "FRESH"
            decay = 1.0
        elif age_hours <= STALE_HOURS:
            freshness = "STALE"
            decay = 0.7
        else:
            freshness = "EXPIRED"
            decay = 0.4

        raw = sum(scores) * decay
        # normalise into a 0-100 opportunity band without inventing inputs
        normalised = 100.0 * (raw / (raw + 3.0)) if raw > 0 else 0.0

        return TopicOpportunity(
            topic=topic,
            score=round(normalised, 2),
            signals={signal: obs.value for signal, obs in latest.items()},
            latest_observed_at=newest,
            freshness_hours=round(age_hours, 2),
            freshness=freshness,
        )

    def ranked_topics(self, scope: ChannelScope) -> list[TopicOpportunity]:
        opportunities = [
            self.opportunity(scope, topic) for topic in self.topics(scope)
        ]
        measured = [o for o in opportunities if o.score is not None]
        measured.sort(key=lambda item: item.score or 0.0, reverse=True)
        unmeasured = [o for o in opportunities if o.score is None]
        return measured + unmeasured

    def snapshot(self, scope: ChannelScope) -> dict[str, Any]:
        ranked = self.ranked_topics(scope)
        fresh = [item for item in ranked if item.freshness in {"FRESH", "STALE"}]
        return {
            "channel_id": scope.channel_id,
            "offline": not bool(fresh),
            "topics": [
                {
                    "topic": item.topic,
                    "score": item.score,
                    "signals": item.signals,
                    "freshness": item.freshness,
                    "freshness_hours": item.freshness_hours,
                    "latest_observed_at": (
                        item.latest_observed_at.isoformat()
                        if item.latest_observed_at
                        else None
                    ),
                }
                for item in ranked
            ],
            "note": (
                "Scores are computed only from locally recorded observations. "
                "NO_DATA means no measurement was ever recorded for that topic."
            ),
        }

    def record_history_entry(
        self,
        scope: ChannelScope,
        *,
        topic: str,
        signal: str,
        value: float,
        source: str,
    ) -> Observation:
        return self.record(
            scope,
            topic=topic,
            signal=signal,
            value=value,
            source=source,
        )


def _row_to_observation(row: sqlite3.Row) -> Observation:
    import json

    return Observation(
        observation_id=row["observation_id"],
        channel_id=row["channel_id"],
        topic=row["topic"],
        signal=row["signal"],
        value=float(row["value"]),
        observed_at=datetime.fromisoformat(row["observed_at"]),
        source=row["source"],
        meta=json.loads(row["meta"]),
    )
