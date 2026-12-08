"""Audit trail for platform actions."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow


@dataclass(frozen=True)
class PlatformAuditEvent:
    audit_id: str
    channel_id: str | None
    actor: str
    action: str
    target: str
    result: str
    detail: dict[str, Any]
    created_at: datetime


class PlatformAudit:
    """Append-only platform audit log."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def record(
        self,
        *,
        actor: str,
        action: str,
        target: str,
        result: str = "OK",
        channel_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> PlatformAuditEvent:
        event = PlatformAuditEvent(
            audit_id=str(uuid4()),
            channel_id=channel_id,
            actor=actor,
            action=action,
            target=target,
            result=result,
            detail=detail or {},
            created_at=utcnow(),
        )
        self._connection.execute(
            """
            INSERT INTO platform_audit (
                audit_id, channel_id, actor, action, target, result, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.audit_id,
                event.channel_id,
                event.actor,
                event.action,
                event.target,
                event.result,
                json.dumps(event.detail, sort_keys=True),
                iso(event.created_at),
            ),
        )
        self._connection.commit()
        return event

    def recent(
        self,
        *,
        channel_id: str | None = None,
        limit: int = 50,
    ) -> list[PlatformAuditEvent]:
        if channel_id is None:
            rows = self._connection.execute(
                "SELECT * FROM platform_audit ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self._connection.execute(
                """
                SELECT * FROM platform_audit
                WHERE channel_id = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (channel_id, limit),
            ).fetchall()

        return [
            PlatformAuditEvent(
                audit_id=row["audit_id"],
                channel_id=row["channel_id"],
                actor=row["actor"],
                action=row["action"],
                target=row["target"],
                result=row["result"],
                detail=json.loads(row["detail"]),
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]
