"""Channel content strategy: ideas, opportunity ranking and calendar.

Ideas are derived from material the channel already owns (trend
observations, research claims and its own publishing memory). When there
is no evidence for a topic the engine says so rather than inventing one.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.research import ResearchLibrary
from shadow_platform.scoping import ChannelScope
from shadow_platform.trends import TopicOpportunity, TrendIntelligence

FORMAT_BY_NICHE = {
    "documentary": ["documentary-long", "case-breakdown", "timeline-explainer"],
    "football": ["analysis-long", "tactical-breakdown", "history-feature"],
    "general": ["explainer", "deep-dive"],
}


@dataclass(frozen=True)
class ContentIdea:
    topic: str
    score: float | None
    rationale: str
    evidence: tuple[str, ...]
    suggested_format: str
    freshness: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "score": self.score,
            "rationale": self.rationale,
            "evidence": list(self.evidence),
            "suggested_format": self.suggested_format,
            "freshness": self.freshness,
        }


@dataclass(frozen=True)
class CalendarSlot:
    slot_date: date
    format: str
    topic: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.slot_date.isoformat(),
            "format": self.format,
            "topic": self.topic,
            "reason": self.reason,
        }


class ContentStrategy:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        research: ResearchLibrary,
        trends: TrendIntelligence,
    ) -> None:
        self._connection = connection
        self.research = research
        self.trends = trends

    def _published_topics(self, scope: ChannelScope) -> set[str]:
        rows = self._connection.execute(
            "SELECT topic, status FROM content_projects WHERE channel_id = ?",
            (scope.channel_id,),
        ).fetchall()
        return {
            row["topic"].strip().lower()
            for row in rows
            if row["status"] not in {"DISCOVERY", "CANCELLED"}
        }

    def _niche(self, scope: ChannelScope) -> str:
        row = self._connection.execute(
            "SELECT niche FROM channels WHERE channel_id = ?", (scope.channel_id,)
        ).fetchone()
        return row["niche"] if row else "general"

    def generate_ideas(
        self,
        scope: ChannelScope,
        *,
        limit: int = 10,
        include_repeated: bool = False,
    ) -> list[ContentIdea]:
        niche = self._niche(scope)
        formats = FORMAT_BY_NICHE.get(niche, FORMAT_BY_NICHE["general"])
        repeated = self._published_topics(scope)
        ideas: list[ContentIdea] = []

        for opportunity in self.trends.ranked_topics(scope):
            if opportunity.score is None:
                continue
            if not include_repeated and opportunity.topic.strip().lower() in repeated:
                continue
            ideas.append(self._idea_from_opportunity(opportunity, formats, repeated))

        if len(ideas) < limit:
            ideas.extend(self._ideas_from_research(scope, formats, repeated, limit))

        ranked = sorted(ideas, key=lambda idea: idea.score or 0.0, reverse=True)
        return ranked[:limit]

    def _idea_from_opportunity(
        self,
        opportunity: TopicOpportunity,
        formats: list[str],
        repeated: set[str],
    ) -> ContentIdea:
        signal_names = ", ".join(sorted(opportunity.signals)) or "no signals"
        rationale = (
            f"Recorded trend signals ({signal_names}) with {opportunity.freshness} "
            f"data {opportunity.freshness_hours}h old."
        )
        if opportunity.topic.strip().lower() in repeated:
            rationale += " Topic already produced recently; only revisit with new evidence."
        return ContentIdea(
            topic=opportunity.topic,
            score=opportunity.score,
            rationale=rationale,
            evidence=tuple(
                f"{name}={value:g}" for name, value in sorted(opportunity.signals.items())
            ),
            suggested_format=formats[0],
            freshness=opportunity.freshness,
        )

    def _ideas_from_research(
        self,
        scope: ChannelScope,
        formats: list[str],
        repeated: set[str],
        limit: int,
    ) -> list[ContentIdea]:
        """Offer topics from the local research library when trends are empty."""

        documents = self.research.list_documents(scope, limit=limit * 3)
        ideas: list[ContentIdea] = []
        for index, document in enumerate(documents):
            topic = document.title.strip()
            if not topic or topic.lower() in repeated:
                continue
            claims = self.research.claims(scope, document_id=document.document_id)
            if not claims:
                continue
            verified = sum(1 for claim in claims if claim.claim_type == "VERIFIED")
            ideas.append(
                ContentIdea(
                    topic=topic,
                    score=None,
                    rationale=(
                        f"Local research document with {len(claims)} extracted claims "
                        f"({verified} verified). No trend measurement exists, so the "
                        "score is unknown rather than invented."
                    ),
                    evidence=(document.document_id,),
                    suggested_format=formats[index % len(formats)],
                    freshness="RESEARCH_ONLY",
                )
            )
            if len(ideas) >= limit:
                break
        return ideas

    def plan_calendar(
        self,
        scope: ChannelScope,
        *,
        start: date,
        slots: int = 8,
        cadence_days: int = 7,
    ) -> list[CalendarSlot]:
        if slots < 1:
            raise PlatformError("Calendar requires at least one slot.")
        if cadence_days < 1:
            raise PlatformError("Calendar cadence must be at least one day.")

        ideas = self.generate_ideas(scope, limit=slots)
        niche = self._niche(scope)
        formats = FORMAT_BY_NICHE.get(niche, FORMAT_BY_NICHE["general"])

        calendar: list[CalendarSlot] = []
        for index in range(slots):
            slot_date = start + timedelta(days=cadence_days * index)
            if index < len(ideas):
                idea = ideas[index]
                calendar.append(
                    CalendarSlot(
                        slot_date=slot_date,
                        format=idea.suggested_format,
                        topic=idea.topic,
                        reason=idea.rationale,
                    )
                )
            else:
                calendar.append(
                    CalendarSlot(
                        slot_date=slot_date,
                        format=formats[index % len(formats)],
                        topic="OPEN SLOT",
                        reason=(
                            "No topic has enough recorded evidence yet; this slot "
                            "stays open instead of being filled with a guess."
                        ),
                    )
                )
        return calendar

    def create_project(
        self,
        scope: ChannelScope,
        *,
        title: str,
        topic: str,
        actor: str = "system",
    ) -> str:
        if not topic.strip():
            raise PlatformError("A content project requires a topic.")
        project_id = str(uuid4())
        now = utcnow()
        self._connection.execute(
            """
            INSERT INTO content_projects (
                project_id, channel_id, title, topic, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'DISCOVERY', ?, ?)
            """,
            (
                project_id,
                scope.channel_id,
                title.strip() or topic.strip(),
                topic.strip(),
                iso(now),
                iso(now),
            ),
        )
        self._connection.commit()
        self._connection.execute(
            """
            INSERT INTO channel_memory (memory_id, channel_id, kind, content,
                source_ref, created_at)
            VALUES (?, ?, 'project', ?, ?, ?)
            """,
            (
                str(uuid4()),
                scope.channel_id,
                json.dumps({"topic": topic, "title": title}),
                project_id,
                iso(now),
            ),
        )
        self._connection.commit()
        return project_id

    def set_project_status(self, scope: ChannelScope, project_id: str, status: str) -> None:
        cursor = self._connection.execute(
            "UPDATE content_projects SET status = ?, updated_at = ? "
            "WHERE project_id = ? AND channel_id = ?",
            (status, iso(utcnow()), project_id, scope.channel_id),
        )
        self._connection.commit()
        if cursor.rowcount == 0:
            raise PlatformError(
                f"Project '{project_id}' does not exist in this channel."
            )

    def projects(self, scope: ChannelScope, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM content_projects WHERE channel_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (scope.channel_id, limit),
        ).fetchall()
        return [
            {
                "project_id": row["project_id"],
                "title": row["title"],
                "topic": row["topic"],
                "status": row["status"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]
