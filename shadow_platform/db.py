"""Platform database lifecycle and migration application."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from database.migrations import migrate_investigation_schema
from shadow_platform.config import PlatformConfig
from shadow_platform.errors import MigrationFailure
from shadow_platform.schema import LATEST_VERSION, MIGRATIONS


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a platform connection usable from worker and dashboard threads.

    Threads share one serialized SQLite connection (``check_same_thread``
    disabled, WAL journal, busy timeout). The worker lease uses
    ``BEGIN IMMEDIATE`` so two workers can never lease the same job.
    """

    target = Path(path)
    if target.parent != Path("."):
        target.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(str(target), check_same_thread=False, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def platform_version(connection: sqlite3.Connection) -> int:
    """Return the applied platform migration version (0 when untouched)."""

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS platform_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    row = connection.execute(
        "SELECT MAX(version) AS version FROM platform_migrations"
    ).fetchone()
    return int(row["version"]) if row and row["version"] is not None else 0


def apply_platform_migrations(connection: sqlite3.Connection) -> int:
    """Apply every outstanding migration in its own transaction."""

    version = platform_version(connection)
    if version > LATEST_VERSION:
        raise MigrationFailure(
            "Platform database schema is newer than this application "
            f"(database={version}, application={LATEST_VERSION})."
        )

    for target, script in MIGRATIONS:
        if target <= version:
            continue
        try:
            connection.executescript(script)
            connection.execute(
                "INSERT INTO platform_migrations (version, applied_at) VALUES (?, ?)",
                (target, iso(utcnow())),
            )
            connection.commit()
        except Exception as exc:
            connection.rollback()
            raise MigrationFailure(
                f"Platform migration {target} failed: {exc}"
            ) from exc
        version = target

    return version


def initialize(path: str | Path) -> sqlite3.Connection:
    """Open the shared Shadow Files database with all schemas applied.

    The original core and investigation schema are applied first, so
    legacy cases, evidence, claims, jobs and audit records keep working.
    """

    connection = connect(path)
    try:
        migrate_investigation_schema(connection)
        apply_platform_migrations(connection)
    except Exception:
        connection.close()
        raise
    return connection


def open_platform_database(config: PlatformConfig) -> sqlite3.Connection:
    config.ensure_directories()
    return initialize(config.database_path)


def connect_path(path: str | Path) -> sqlite3.Connection:
    """Open the platform database at an explicit path (tests, tooling)."""

    return initialize(path)
