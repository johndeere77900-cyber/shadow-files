"""Durable job queue.

Jobs survive process restarts, are leased by exactly one worker, retry
with bounded attempts and are recovered when a worker stops
heartbeating. Idempotency keys prevent duplicate work such as a second
upload of the same production.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import JobError

QUEUED = "QUEUED"
RUNNING = "RUNNING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"

TERMINAL = {SUCCEEDED, FAILED, CANCELLED}


@dataclass(frozen=True)
class Job:
    job_id: str
    channel_id: str | None
    kind: str
    payload: dict[str, Any]
    status: str
    attempts: int
    max_attempts: int
    priority: int
    available_at: datetime
    lease_expires_at: datetime | None
    worker_id: str | None
    idempotency_key: str | None
    error: str | None
    result: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL


def _row_to_job(row: sqlite3.Row) -> Job:
    return Job(
        job_id=row["job_id"],
        channel_id=row["channel_id"],
        kind=row["kind"],
        payload=json.loads(row["payload"]),
        status=row["status"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        priority=row["priority"],
        available_at=datetime.fromisoformat(row["available_at"]),
        lease_expires_at=(
            datetime.fromisoformat(row["lease_expires_at"])
            if row["lease_expires_at"]
            else None
        ),
        worker_id=row["worker_id"],
        idempotency_key=row["idempotency_key"],
        error=row["error"],
        result=json.loads(row["result"]) if row["result"] else None,
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


class JobQueue:
    """SQLite-backed durable queue with leases, retries and events."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    # -- producer -----------------------------------------------------

    def enqueue(
        self,
        *,
        kind: str,
        channel_id: str | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 3,
        priority: int = 0,
        delay_seconds: int = 0,
    ) -> Job:
        if kind is None or not str(kind).strip():
            raise JobError("Job kind is required.")
        if max_attempts < 1:
            raise JobError("max_attempts must be at least 1.")

        if idempotency_key is not None:
            existing = self._connection.execute(
                "SELECT * FROM platform_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                return _row_to_job(existing)

        now = utcnow()
        available = now + timedelta(seconds=max(0, delay_seconds))
        job_id = str(uuid4())

        try:
            self._connection.execute(
                """
                INSERT INTO platform_jobs (
                    job_id, channel_id, kind, payload, status, attempts,
                    max_attempts, priority, available_at, idempotency_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    channel_id,
                    kind,
                    json.dumps(payload or {}, sort_keys=True),
                    QUEUED,
                    max_attempts,
                    priority,
                    iso(available),
                    idempotency_key,
                    iso(now),
                    iso(now),
                ),
            )
            self._connection.commit()
        except sqlite3.IntegrityError:
            # A concurrent producer won the idempotency race.
            existing = self._connection.execute(
                "SELECT * FROM platform_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is None:  # pragma: no cover - defensive
                raise
            return _row_to_job(existing)

        self._event(job_id, "enqueued", {"kind": kind, "priority": priority})
        return self.get(job_id)

    # -- consumer -----------------------------------------------------

    def lease(
        self,
        *,
        worker_id: str,
        kinds: tuple[str, ...] | None = None,
        lease_seconds: int = 120,
    ) -> Job | None:
        """Atomically lease the highest-priority available job."""

        if lease_seconds <= 0:
            raise JobError("lease_seconds must be positive.")

        now = utcnow()

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            sql = (
                "SELECT * FROM platform_jobs WHERE status = ? AND available_at <= ?"
            )
            params: list[Any] = [QUEUED, iso(now)]
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                sql += f" AND kind IN ({placeholders})"
                params.extend(kinds)
            sql += " ORDER BY priority DESC, available_at ASC LIMIT 1"
            row = self._connection.execute(sql, params).fetchone()

            if row is None:
                self._connection.commit()
                return None

            expires = now + timedelta(seconds=lease_seconds)
            self._connection.execute(
                """
                UPDATE platform_jobs SET status = ?, worker_id = ?, attempts = attempts + 1,
                    lease_expires_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (RUNNING, worker_id, iso(expires), iso(now), row["job_id"]),
            )
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise

        self._event(
            row["job_id"], "leased", {"worker_id": worker_id, "expires_at": iso(expires)}
        )
        return self.get(row["job_id"])

    def heartbeat(self, job_id: str, worker_id: str, *, lease_seconds: int = 120) -> None:
        now = utcnow()
        cursor = self._connection.execute(
            """
            UPDATE platform_jobs SET lease_expires_at = ?, updated_at = ?
            WHERE job_id = ? AND worker_id = ? AND status = ?
            """,
            (
                iso(now + timedelta(seconds=lease_seconds)),
                iso(now),
                job_id,
                worker_id,
                RUNNING,
            ),
        )
        self._connection.commit()
        if cursor.rowcount == 0:
            raise JobError(
                f"Job '{job_id}' is not leased to worker '{worker_id}'."
            )

    def complete(
        self,
        job_id: str,
        worker_id: str,
        result: dict[str, Any] | None = None,
    ) -> Job:
        now = utcnow()
        cursor = self._connection.execute(
            """
            UPDATE platform_jobs SET status = ?, result = ?, lease_expires_at = NULL,
                error = NULL, updated_at = ?
            WHERE job_id = ? AND worker_id = ? AND status IN (?, ?)
            """,
            (
                SUCCEEDED,
                json.dumps(result or {}, sort_keys=True),
                iso(now),
                job_id,
                worker_id,
                QUEUED,
                RUNNING,
            ),
        )
        self._connection.commit()
        if cursor.rowcount == 0:
            raise JobError(f"Job '{job_id}' cannot be completed by '{worker_id}'.")
        self._event(job_id, "completed", {"worker_id": worker_id})
        return self.get(job_id)

    def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        retry_backoff_seconds: int = 0,
    ) -> Job:
        job = self.get(job_id)
        now = utcnow()
        can_retry = job.attempts < job.max_attempts

        if can_retry:
            status = QUEUED
            available = now + timedelta(seconds=max(0, retry_backoff_seconds))
            self._connection.execute(
                """
                UPDATE platform_jobs SET status = ?, error = ?, worker_id = NULL,
                    lease_expires_at = NULL, available_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (status, error[:4000], iso(available), iso(now), job_id),
            )
        else:
            self._connection.execute(
                """
                UPDATE platform_jobs SET status = ?, error = ?, worker_id = NULL,
                    lease_expires_at = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (FAILED, error[:4000], iso(now), job_id),
            )

        self._connection.commit()
        self._event(
            job_id,
            "retry_scheduled" if can_retry else "failed",
            {"worker_id": worker_id, "error": error[:500], "attempts": job.attempts},
        )
        return self.get(job_id)

    def cancel(self, job_id: str, *, reason: str = "") -> Job:
        job = self.get(job_id)
        if job.terminal:
            raise JobError(f"Job '{job_id}' is already {job.status}.")
        self._connection.execute(
            "UPDATE platform_jobs SET status = ?, error = ?, updated_at = ? WHERE job_id = ?",
            (CANCELLED, reason[:4000] or None, iso(utcnow()), job_id),
        )
        self._connection.commit()
        self._event(job_id, "cancelled", {"reason": reason})
        return self.get(job_id)

    def recover_expired_leases(self) -> list[Job]:
        """Requeue or fail platform_jobs whose worker stopped heartbeating."""

        now = utcnow()
        rows = self._connection.execute(
            "SELECT * FROM platform_jobs WHERE status = ? AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at < ?",
            (RUNNING, iso(now)),
        ).fetchall()

        recovered: list[Job] = []
        for row in rows:
            job = _row_to_job(row)
            worker = job.worker_id or "unknown"
            if job.attempts < job.max_attempts:
                self._connection.execute(
                    """
                    UPDATE platform_jobs SET status = ?, worker_id = NULL,
                        lease_expires_at = NULL, error = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        QUEUED,
                        f"Lease expired (worker {worker}); requeued.",
                        iso(now),
                        job.job_id,
                    ),
                )
                self._event(
                    job.job_id, "lease_expired_requeued", {"worker_id": worker}
                )
            else:
                self._connection.execute(
                    """
                    UPDATE platform_jobs SET status = ?, worker_id = NULL,
                        lease_expires_at = NULL, error = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        FAILED,
                        f"Lease expired (worker {worker}); attempts exhausted.",
                        iso(now),
                        job.job_id,
                    ),
                )
                self._event(job.job_id, "lease_expired_failed", {"worker_id": worker})
            recovered.append(self.get(job.job_id))

        self._connection.commit()
        return recovered

    # -- reads --------------------------------------------------------

    def get(self, job_id: str) -> Job:
        row = self._connection.execute(
            "SELECT * FROM platform_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobError(f"Job '{job_id}' does not exist.")
        return _row_to_job(row)

    def find(self, job_id: str) -> Job | None:
        row = self._connection.execute(
            "SELECT * FROM platform_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return _row_to_job(row) if row else None

    def list_jobs(
        self,
        *,
        channel_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[Job]:
        clauses: list[str] = []
        params: list[Any] = []
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._connection.execute(
            f"SELECT * FROM platform_jobs{where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_job(row) for row in rows]

    def stats(self) -> dict[str, int]:
        rows = self._connection.execute(
            "SELECT status, COUNT(*) AS total FROM platform_jobs GROUP BY status"
        ).fetchall()
        return {row["status"]: int(row["total"]) for row in rows}

    def events(self, job_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM platform_job_events WHERE job_id = ? ORDER BY created_at ASC",
            (job_id,),
        ).fetchall()
        return [
            {
                "event_type": row["event_type"],
                "detail": json.loads(row["detail"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # -- internal -----------------------------------------------------

    def _event(self, job_id: str, event_type: str, detail: dict[str, Any]) -> None:
        self._connection.execute(
            """
            INSERT INTO platform_job_events (event_id, job_id, event_type, detail, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                job_id,
                event_type,
                json.dumps(detail, sort_keys=True, default=str),
                iso(datetime.now(timezone.utc)),
            ),
        )
        self._connection.commit()
