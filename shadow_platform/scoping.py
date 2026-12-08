"""Channel isolation enforcement for the data-access layer.

Every platform repository receives a :class:`ChannelScope`. Queries are
parameterised by that scope, and any row that carries a different
``channel_id`` raises :class:`ChannelIsolationError` instead of being
silently returned.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping

from shadow_platform.errors import (
    ChannelIsolationError,
    ChannelNotFound,
    ChannelNotOperational,
)


@dataclass(frozen=True)
class ChannelScope:
    """The single channel a repository instance is allowed to touch."""

    channel_id: str

    def __post_init__(self) -> None:
        if not self.channel_id or not self.channel_id.strip():
            raise ChannelIsolationError("A channel scope requires a channel id.")

    def __str__(self) -> str:
        return self.channel_id


def require_channel(
    connection: sqlite3.Connection,
    channel_id: str,
    *,
    operational: bool = False,
) -> Mapping[str, Any]:
    """Return the channel row or raise a precise channel error."""

    row = connection.execute(
        "SELECT * FROM channels WHERE channel_id = ?",
        (channel_id,),
    ).fetchone()

    if row is None:
        raise ChannelNotFound(f"Channel '{channel_id}' does not exist.")

    if operational and row["status"] != "ACTIVE":
        raise ChannelNotOperational(
            f"Channel '{row['slug']}' is {row['status']} and cannot run work."
        )

    return row


def assert_in_scope(row: Mapping[str, Any] | None, channel_id: str) -> None:
    """Reject a row belonging to another channel."""

    if row is None:
        return
    owner = row["channel_id"] if "channel_id" in row.keys() else None
    if owner is not None and owner != channel_id:
        raise ChannelIsolationError(
            "Cross-channel access blocked: record belongs to a different channel."
        )


def scoped_row(
    connection: sqlite3.Connection,
    table: str,
    key_column: str,
    key_value: str,
    scope: ChannelScope,
) -> Mapping[str, Any] | None:
    """Fetch one row by key, but only inside the active channel scope."""

    row = connection.execute(
        f"SELECT * FROM {table} WHERE {key_column} = ? AND channel_id = ?",
        (key_value, scope.channel_id),
    ).fetchone()

    if row is None:
        return None

    assert_in_scope(row, scope.channel_id)
    return row
