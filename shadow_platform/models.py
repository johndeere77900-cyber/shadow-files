"""Model registry with evaluation history and rollback.

Models are ordinary local artefacts (statistics, classifiers, TTS voice
bundles, embedding indexes). Every activation keeps its predecessor so a
regression can be rolled back with evidence.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.scoping import assert_in_scope


@dataclass(frozen=True)
class ModelEntry:
    model_id: str
    channel_id: str | None
    name: str
    task: str
    engine: str
    version: str
    path: str | None
    status: str
    evaluation: dict[str, Any]
    active: bool
    created_at: datetime

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["created_at"] = self.created_at.isoformat()
        return data


class ModelRegistry:
    """Channel-aware registry of local models."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def register(
        self,
        *,
        name: str,
        task: str,
        engine: str,
        version: str,
        channel_id: str | None = None,
        path: str | None = None,
        status: str = "AVAILABLE",
        evaluation: dict[str, Any] | None = None,
    ) -> ModelEntry:
        if not name.strip() or not task.strip() or not version.strip():
            raise PlatformError("Model name, task and version are required.")

        model_id = str(uuid4())
        self._connection.execute(
            """
            INSERT INTO model_registry (
                model_id, channel_id, name, task, engine, version, path,
                status, evaluation, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                model_id,
                channel_id,
                name.strip(),
                task.strip(),
                engine.strip(),
                version.strip(),
                path,
                status,
                json.dumps(evaluation or {}, sort_keys=True),
                iso(utcnow()),
            ),
        )
        self._connection.commit()
        return self.get(model_id)

    def get(self, model_id: str) -> ModelEntry:
        row = self._connection.execute(
            "SELECT * FROM model_registry WHERE model_id = ?", (model_id,)
        ).fetchone()
        if row is None:
            raise PlatformError(f"Model '{model_id}' is not registered.")
        return _row_to_entry(row)

    def list_models(
        self,
        *,
        channel_id: str | None = None,
        task: str | None = None,
        include_global: bool = True,
    ) -> list[ModelEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if channel_id is not None:
            if include_global:
                clauses.append("(channel_id = ? OR channel_id IS NULL)")
            else:
                clauses.append("channel_id = ?")
            params.append(channel_id)
        if task is not None:
            clauses.append("task = ?")
            params.append(task)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._connection.execute(
            f"SELECT * FROM model_registry{where} ORDER BY created_at ASC",
            params,
        ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def active_for(self, *, channel_id: str, task: str) -> ModelEntry | None:
        """Return the channel model, else the global model, for a task."""

        rows = self.list_models(channel_id=channel_id, task=task)
        active = [row for row in rows if row.active]
        channel_specific = [row for row in active if row.channel_id == channel_id]
        if channel_specific:
            return channel_specific[-1]
        return active[-1] if active else None

    def record_evaluation(
        self,
        model_id: str,
        metrics: dict[str, Any],
        *,
        dataset: str | None = None,
    ) -> ModelEntry:
        entry = self.get(model_id)
        evaluation = dict(entry.evaluation)
        evaluation.setdefault("history", []).append(
            {
                "recorded_at": iso(utcnow()),
                "dataset": dataset,
                "metrics": metrics,
            }
        )
        evaluation["latest"] = metrics
        self._connection.execute(
            "UPDATE model_registry SET evaluation = ? WHERE model_id = ?",
            (json.dumps(evaluation, sort_keys=True), model_id),
        )
        self._connection.commit()
        return self.get(model_id)

    def activate(self, model_id: str) -> ModelEntry:
        """Activate one model for its task and deactivate the others."""

        entry = self.get(model_id)
        rows = self._connection.execute(
            "SELECT model_id FROM model_registry WHERE task = ? AND "
            "(channel_id IS ? OR channel_id = ?)",
            (
                entry.task,
                entry.channel_id,
                entry.channel_id,
            ),
        ).fetchall()
        for row in rows:
            self._connection.execute(
                "UPDATE model_registry SET active = 0 WHERE model_id = ?",
                (row["model_id"],),
            )
        self._connection.execute(
            "UPDATE model_registry SET active = 1 WHERE model_id = ?", (model_id,)
        )
        self._connection.commit()
        return self.get(model_id)

    def rollback(self, model_id: str) -> ModelEntry:
        """Reactivate the previous model version for the same task/scope."""

        current = self.get(model_id)
        rows = self._connection.execute(
            """
            SELECT * FROM model_registry
            WHERE task = ? AND version != ? AND (channel_id IS ? OR channel_id = ?)
            ORDER BY created_at DESC LIMIT 1
            """,
            (
                current.task,
                current.version,
                current.channel_id,
                current.channel_id,
            ),
        ).fetchone()
        if rows is None:
            raise PlatformError(
                "No earlier model version exists to roll back to."
            )
        previous = _row_to_entry(rows)
        return self.activate(previous.model_id)


def _row_to_entry(row: sqlite3.Row) -> ModelEntry:
    return ModelEntry(
        model_id=row["model_id"],
        channel_id=row["channel_id"],
        name=row["name"],
        task=row["task"],
        engine=row["engine"],
        version=row["version"],
        path=row["path"],
        status=row["status"],
        evaluation=json.loads(row["evaluation"]),
        active=bool(row["active"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )
