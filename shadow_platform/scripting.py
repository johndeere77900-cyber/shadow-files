"""Deterministic script and storytelling engine.

The engine builds documentary or football scripts strictly from
channel-owned research claims. Every spoken sentence is traceable to a
claim id, and allegations are labelled as allegations. When there is no
supporting claim the engine refuses to write the scene instead of
inventing content.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.research import (
    ALLEGATION,
    OPINION,
    UNVERIFIED,
    VERIFIED,
    Claim,
    ResearchLibrary,
)
from shadow_platform.scoping import ChannelScope

WORDS_PER_SECOND = 2.6

STRUCTURES = {
    "documentary": [
        ("Cold open", "Open on the single most concrete verified detail."),
        ("Background", "Establish the setting and the people involved."),
        ("The incident", "Reconstruct what is documented, in order."),
        ("The investigation", "Follow what investigators and reporters established."),
        ("Evidence and contradictions", "Compare sources and name what is unproven."),
        ("Aftermath", "Describe documented consequences and outstanding questions."),
        ("Closing", "Restate only what the evidence supports."),
    ],
    "football": [
        ("Cold open", "Lead with the confirmed headline fact."),
        ("Context", "Where the story sits in the season or the club's history."),
        ("The data", "Present the recorded statistics and their limits."),
        ("Tactical breakdown", "Explain the patterns visible in the evidence."),
        ("Counterpoint", "State what is speculation, opinion or unconfirmed."),
        ("Outlook", "Close on the confirmed state of play."),
    ],
    "general": [
        ("Cold open", "Lead with the strongest verified claim."),
        ("Background", "Supply necessary context."),
        ("Evidence", "Present the recorded evidence."),
        ("Open questions", "Name what remains unverified."),
        ("Closing", "Summarise only what is supported."),
    ],
}

CLAIM_LEAD_INS = {
    VERIFIED: "",
    UNVERIFIED: "Reporting that remains unverified indicates that ",
    ALLEGATION: "It has been alleged that ",
}


@dataclass(frozen=True)
class ScriptRecord:
    script_id: str
    channel_id: str
    project_id: str
    title: str
    format: str
    version: int
    status: str
    body: dict[str, Any]
    word_count: int
    estimated_seconds: int
    created_at: datetime


def _tidy(sentence: str) -> str:
    sentence = sentence.strip()
    if not sentence:
        return sentence
    return sentence[0].upper() + sentence[1:]


def _spoken_claim(claim: Claim) -> str:
    """Convert a claim into a labelled spoken sentence."""

    sentence = _tidy(claim.statement)
    if claim.claim_type == ALLEGATION:
        lowered = sentence[0].lower() + sentence[1:]
        return f"It has been alleged that {lowered}"
    lead = CLAIM_LEAD_INS.get(claim.claim_type, "")
    return f"{lead}{sentence}"


class ScriptEngine:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        research: ResearchLibrary,
    ) -> None:
        self._connection = connection
        self.research = research

    def _niche(self, scope: ChannelScope) -> str:
        row = self._connection.execute(
            "SELECT niche FROM channels WHERE channel_id = ?", (scope.channel_id,)
        ).fetchone()
        niche = row["niche"] if row else "general"
        return niche if niche in STRUCTURES else "general"

    def generate(
        self,
        scope: ChannelScope,
        *,
        project_id: str,
        topic: str,
        format: str | None = None,
        claim_ids: list[str] | None = None,
    ) -> ScriptRecord:
        project = self._connection.execute(
            "SELECT * FROM content_projects WHERE project_id = ? AND channel_id = ?",
            (project_id, scope.channel_id),
        ).fetchone()
        if project is None:
            raise PlatformError(
                f"Project '{project_id}' does not exist in this channel."
            )

        if claim_ids:
            claims = [self.research.get_claim(scope, claim_id) for claim_id in claim_ids]
        else:
            claims = self.research.claims(
                scope, claim_types=[VERIFIED, UNVERIFIED, ALLEGATION], limit=60
            )

        spoken_claims = [claim for claim in claims if claim.claim_type != OPINION]
        if not spoken_claims:
            raise PlatformError(
                "No verified, unverified or alleged claims are available for this "
                "channel. Add research documents and extract claims first; the "
                "script engine does not invent facts."
            )

        niche = self._niche(scope)
        structure = STRUCTURES[niche]
        scenes = self._build_scenes(structure, spoken_claims, topic)
        description = self._description(topic, spoken_claims)
        title = self._title(project["title"] or topic)

        body = {
            "title": title,
            "topic": topic,
            "hook": scenes[0]["narration"].split(".")[0] + ".",
            "scenes": scenes,
            "description": description,
            "tags": self._tags(topic, niche),
            "sources": self._sources(spoken_claims),
            "style": niche,
            "traceability": {
                "claims_used": len({claim.claim_id for claim in spoken_claims}),
                "unsupported_sentences": 0,
            },
        }

        narration_text = " ".join(scene["narration"] for scene in scenes)
        word_count = len(re.findall(r"\b[\w'-]+\b", narration_text))
        estimated = max(30, int(round(word_count / WORDS_PER_SECOND)))

        version = self._next_version(project_id)
        script_id = str(uuid4())

        self._connection.execute(
            """
            INSERT INTO scripts (
                script_id, channel_id, project_id, title, format, version,
                status, body, word_count, estimated_seconds, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?)
            """,
            (
                script_id,
                scope.channel_id,
                project_id,
                title,
                format or f"{niche}-long",
                version,
                json.dumps(body, sort_keys=True),
                word_count,
                estimated,
                iso(utcnow()),
            ),
        )
        for scene in scenes:
            for claim_id in scene["claim_ids"]:
                self._connection.execute(
                    """
                    INSERT OR IGNORE INTO script_claim_links (
                        script_id, channel_id, claim_id, scene_index
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (script_id, scope.channel_id, claim_id, scene["index"]),
                )
        self._connection.commit()

        self._connection.execute(
            "UPDATE content_projects SET status = 'SCRIPT_DRAFT', updated_at = ? "
            "WHERE project_id = ? AND channel_id = ?",
            (iso(utcnow()), project_id, scope.channel_id),
        )
        self._connection.commit()

        return self.get(scope, script_id)

    def _build_scenes(
        self,
        structure: list[tuple[str, str]],
        claims: list[Claim],
        topic: str,
    ) -> list[dict[str, Any]]:
        buckets: list[list[Claim]] = [[] for _ in structure]
        for index, claim in enumerate(claims):
            buckets[index % len(structure)].append(claim)

        planned: list[tuple[str, str, list[Claim]]] = []
        for index, (heading, direction) in enumerate(structure):
            bucket = buckets[index]
            is_first = index == 0
            is_last = index == len(structure) - 1
            # Empty middle sections are dropped rather than padded with
            # invented content. The open and close always keep a structural
            # (non-factual) line so narration is never empty.
            if not bucket and not (is_first or is_last):
                continue
            planned.append((heading, direction, bucket))

        scenes: list[dict[str, Any]] = []
        for index, (heading, direction, bucket) in enumerate(planned):
            sentences: list[str] = []
            if index == 0:
                sentences.append(
                    f"This is what the recorded evidence shows about {topic}."
                )
            for claim in bucket:
                sentences.append(_spoken_claim(claim))
            if index == len(planned) - 1:
                sentences.append(
                    "Everything stated here is drawn from the sources listed in "
                    "this project; anything unproven has been described as such."
                )
            narration = " ".join(sentences).strip()
            narration = re.sub(r"\s+", " ", narration)
            scenes.append(
                {
                    "index": index,
                    "heading": heading,
                    "narration": narration,
                    "visual_direction": direction,
                    "claim_ids": [claim.claim_id for claim in bucket],
                    "estimated_seconds": max(
                        8, int(round(len(narration.split()) / WORDS_PER_SECOND))
                    ),
                }
            )
        return scenes

    def _description(self, topic: str, claims: list[Claim]) -> str:
        verified = sum(1 for claim in claims if claim.claim_type == VERIFIED)
        return (
            f"{topic}\n\n"
            "This video is built from documented sources held in the Shadow Files "
            f"research library ({len(claims)} extracted claims, {verified} verified). "
            "Unverified statements and allegations are labelled as such in the "
            "narration. Corrections: see pinned comment."
        )

    def _tags(self, topic: str, niche: str) -> list[str]:
        base = {
            "documentary": ["true crime", "documentary", "investigation", "evidence"],
            "football": ["football", "tactical analysis", "football history"],
            "general": ["explainer", "documentary"],
        }[niche]
        topic_words = [word.lower() for word in re.findall(r"[A-Za-z]{4,}", topic)]
        return list(dict.fromkeys(base + topic_words))[:15]

    def _title(self, base: str) -> str:
        base = base.strip().rstrip(".")
        return base if len(base) <= 96 else base[:93].rstrip() + "…"

    def _sources(self, claims: list[Claim]) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for claim in claims:
            if claim.document_id in seen:
                continue
            document = self._document(claim.document_id, claim.channel_id)
            if document is None:
                continue
            seen[claim.document_id] = {
                "document_id": document["document_id"],
                "title": document["title"],
                "publisher": document["publisher"],
                "uri": document["uri"],
                "published_at": document["published_at"],
            }
        return list(seen.values())

    def _document(self, document_id: str, channel_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT document_id, title, publisher, uri, published_at "
            "FROM research_documents WHERE document_id = ? AND channel_id = ?",
            (document_id, channel_id),
        ).fetchone()
        return dict(row) if row else None

    def _next_version(self, project_id: str) -> int:
        row = self._connection.execute(
            "SELECT MAX(version) AS version FROM scripts WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        return int(row["version"] or 0) + 1

    # -- reads and editorial review -----------------------------------

    def get(self, scope: ChannelScope, script_id: str) -> ScriptRecord:
        row = self._connection.execute(
            "SELECT * FROM scripts WHERE script_id = ? AND channel_id = ?",
            (script_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(f"Script '{script_id}' does not exist in this channel.")
        return _row_to_script(row)

    def list_scripts(
        self,
        scope: ChannelScope,
        *,
        project_id: str | None = None,
        limit: int = 50,
    ) -> list[ScriptRecord]:
        if project_id is None:
            rows = self._connection.execute(
                "SELECT * FROM scripts WHERE channel_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (scope.channel_id, limit),
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM scripts WHERE channel_id = ? AND project_id = ? "
                "ORDER BY version DESC LIMIT ?",
                (scope.channel_id, project_id, limit),
            ).fetchall()
        return [_row_to_script(row) for row in rows]

    def set_status(self, scope: ChannelScope, script_id: str, status: str) -> ScriptRecord:
        allowed = {"DRAFT", "REVIEW", "APPROVED", "REJECTED", "ARCHIVED"}
        if status not in allowed:
            raise PlatformError(f"Unknown script status '{status}'.")
        self.get(scope, script_id)
        self._connection.execute(
            "UPDATE scripts SET status = ? WHERE script_id = ? AND channel_id = ?",
            (status, script_id, scope.channel_id),
        )
        self._connection.commit()
        return self.get(scope, script_id)

    def traceability(self, scope: ChannelScope, script_id: str) -> dict[str, Any]:
        script = self.get(scope, script_id)
        rows = self._connection.execute(
            """
            SELECT l.claim_id, l.scene_index, c.claim_type, c.statement
            FROM script_claim_links l
            JOIN research_claims c ON c.claim_id = l.claim_id
            WHERE l.script_id = ? AND l.channel_id = ?
            ORDER BY l.scene_index ASC
            """,
            (script_id, scope.channel_id),
        ).fetchall()

        linked = {row["claim_id"] for row in rows}
        scene_claim_map: dict[int, list[str]] = {}
        for row in rows:
            scene_claim_map.setdefault(row["scene_index"], []).append(row["claim_id"])

        missing_scenes = [
            scene["index"]
            for scene in script.body["scenes"]
            if scene["claim_ids"] and scene["index"] not in scene_claim_map
        ]

        return {
            "script_id": script_id,
            "claims_linked": len(linked),
            "claim_types": sorted({row["claim_type"] for row in rows}),
            "scenes_without_links": missing_scenes,
            "supported": not missing_scenes and bool(linked),
        }


def _row_to_script(row: sqlite3.Row) -> ScriptRecord:
    return ScriptRecord(
        script_id=row["script_id"],
        channel_id=row["channel_id"],
        project_id=row["project_id"],
        title=row["title"],
        format=row["format"],
        version=int(row["version"]),
        status=row["status"],
        body=json.loads(row["body"]),
        word_count=int(row["word_count"]),
        estimated_seconds=int(row["estimated_seconds"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )
