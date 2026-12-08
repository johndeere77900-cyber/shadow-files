"""Worker registration, heartbeats and job execution.

A worker is replaceable: everything it needs lives in the job payload
and the database, so a crashed worker never loses project state. The
central platform keeps operating when every worker is offline; jobs
simply stay queued.
"""

from __future__ import annotations

import json
import sqlite3
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import CapabilityUnavailable, JobError
from shadow_platform.jobs import FAILED, Job, JobQueue

Handler = Callable[[Job], dict[str, Any] | None]


@dataclass(frozen=True)
class WorkerInfo:
    worker_id: str
    name: str
    capabilities: tuple[str, ...]
    status: str
    registered_at: datetime
    last_heartbeat: datetime
    meta: dict[str, Any]


class WorkerRegistry:
    """Tracks workers so the platform knows what capacity exists."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def register(
        self,
        *,
        worker_id: str,
        name: str,
        capabilities: tuple[str, ...] = (),
        meta: dict[str, Any] | None = None,
    ) -> WorkerInfo:
        now = utcnow()
        self._connection.execute(
            """
            INSERT INTO workers (
                worker_id, name, capabilities, status, registered_at,
                last_heartbeat, meta
            ) VALUES (?, ?, ?, 'ONLINE', ?, ?, ?)
            ON CONFLICT(worker_id) DO UPDATE SET
                name = excluded.name,
                capabilities = excluded.capabilities,
                status = 'ONLINE',
                last_heartbeat = excluded.last_heartbeat,
                meta = excluded.meta
            """,
            (
                worker_id,
                name,
                json.dumps(sorted(capabilities)),
                iso(now),
                iso(now),
                json.dumps(meta or {}, sort_keys=True),
            ),
        )
        self._connection.commit()
        return self.get(worker_id)

    def heartbeat(self, worker_id: str) -> None:
        cursor = self._connection.execute(
            "UPDATE workers SET last_heartbeat = ?, status = 'ONLINE' "
            "WHERE worker_id = ?",
            (iso(utcnow()), worker_id),
        )
        self._connection.commit()
        if cursor.rowcount == 0:
            raise JobError(f"Worker '{worker_id}' is not registered.")

    def get(self, worker_id: str) -> WorkerInfo:
        row = self._connection.execute(
            "SELECT * FROM workers WHERE worker_id = ?", (worker_id,)
        ).fetchone()
        if row is None:
            raise JobError(f"Worker '{worker_id}' is not registered.")
        return _row_to_worker(row)

    def list_workers(self) -> list[WorkerInfo]:
        return [
            _row_to_worker(row)
            for row in self._connection.execute(
                "SELECT * FROM workers ORDER BY registered_at ASC"
            ).fetchall()
        ]

    def online(self, *, stale_after_seconds: int = 90) -> list[WorkerInfo]:
        cutoff = utcnow() - timedelta(seconds=stale_after_seconds)
        return [
            worker
            for worker in self.list_workers()
            if worker.status == "ONLINE" and worker.last_heartbeat >= cutoff
        ]

    def mark_stale_offline(self, *, stale_after_seconds: int = 90) -> int:
        cutoff = utcnow() - timedelta(seconds=stale_after_seconds)
        cursor = self._connection.execute(
            "UPDATE workers SET status = 'STALE' WHERE status = 'ONLINE' "
            "AND last_heartbeat < ?",
            (iso(cutoff),),
        )
        self._connection.commit()
        return cursor.rowcount


def _row_to_worker(row: sqlite3.Row) -> WorkerInfo:
    return WorkerInfo(
        worker_id=row["worker_id"],
        name=row["name"],
        capabilities=tuple(json.loads(row["capabilities"])),
        status=row["status"],
        registered_at=datetime.fromisoformat(row["registered_at"]),
        last_heartbeat=datetime.fromisoformat(row["last_heartbeat"]),
        meta=json.loads(row["meta"]),
    )


class WorkerRunner:
    """Executes leased jobs with capability checks and failure reporting."""

    def __init__(
        self,
        *,
        queue: JobQueue,
        registry: WorkerRegistry,
        worker_id: str,
        name: str,
        capabilities: tuple[str, ...],
        handlers: dict[str, Handler],
    ) -> None:
        self.queue = queue
        self.registry = registry
        self.worker_id = worker_id
        self.name = name
        self.capabilities = capabilities
        self.handlers = handlers

    def start(self) -> WorkerInfo:
        return self.registry.register(
            worker_id=self.worker_id,
            name=self.name,
            capabilities=self.capabilities,
            meta={"handler_kinds": sorted(self.handlers)},
        )

    def run_once(self, *, lease_seconds: int = 120) -> Job | None:
        """Lease and execute at most one job. Returns None when idle."""

        self.registry.heartbeat(self.worker_id)
        job = self.queue.lease(
            worker_id=self.worker_id,
            kinds=tuple(self.handlers),
            lease_seconds=lease_seconds,
        )
        if job is None:
            return None

        handler = self.handlers[job.kind]
        try:
            result = handler(job) or {}
        except CapabilityUnavailable as exc:
            # Never fall back to a paid hosted service. Record the gap.
            return self.queue.fail(
                job.job_id, self.worker_id, f"capability unavailable: {exc}"
            )
        except Exception as exc:  # noqa: BLE001 - reported, then retried
            detail = "".join(
                traceback.format_exception_only(type(exc), exc)
            ).strip()
            return self.queue.fail(
                job.job_id,
                self.worker_id,
                detail,
                retry_backoff_seconds=5,
            )

        return self.queue.complete(job.job_id, self.worker_id, result)

    def run_batch(self, *, max_jobs: int = 10, lease_seconds: int = 120) -> list[Job]:
        executed: list[Job] = []
        for _ in range(max_jobs):
            job = self.run_once(lease_seconds=lease_seconds)
            if job is None:
                break
            executed.append(job)
        return executed


def is_failed(job: Job | None) -> bool:
    return job is not None and job.status == FAILED
