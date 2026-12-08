"""Channel-scoped media library with provenance and licence tracking."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from shadow_platform.db import iso, utcnow
from shadow_platform.errors import PlatformError
from shadow_platform.scoping import ChannelScope

KINDS = {"image", "video", "audio", "music", "narration", "font", "graphic", "template"}


@dataclass(frozen=True)
class Asset:
    asset_id: str
    channel_id: str
    kind: str
    path: str
    sha256: str
    byte_size: int
    licence: str
    source: str
    meta: dict[str, Any]
    created_at: datetime


class AssetLibrary:
    """Tracks every media file a channel is allowed to use."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        storage_root: Path,
    ) -> None:
        self._connection = connection
        self._storage_root = Path(storage_root)

    def import_file(
        self,
        scope: ChannelScope,
        path: str | Path,
        *,
        kind: str,
        licence: str = "UNKNOWN",
        source: str = "",
        meta: dict[str, Any] | None = None,
        copy_into_workspace: bool = True,
    ) -> Asset:
        import json

        if kind not in KINDS:
            raise PlatformError(
                f"Unknown asset kind '{kind}'. Known: {', '.join(sorted(KINDS))}"
            )

        source_path = Path(path)
        if not source_path.is_file():
            raise PlatformError(f"Asset file does not exist: {source_path}")

        digest = hashlib.sha256(source_path.read_bytes()).hexdigest()

        existing = self._connection.execute(
            "SELECT * FROM assets WHERE channel_id = ? AND sha256 = ?",
            (scope.channel_id, digest),
        ).fetchone()
        if existing is not None:
            return _row_to_asset(existing)

        slug_row = self._connection.execute(
            "SELECT slug FROM channels WHERE channel_id = ?", (scope.channel_id,)
        ).fetchone()
        if slug_row is None:
            raise PlatformError(f"Channel '{scope.channel_id}' does not exist.")
        slug = slug_row["slug"]

        if copy_into_workspace:
            destination = (
                self._storage_root / slug / "assets" / kind / f"{digest[:16]}{source_path.suffix}"
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                shutil.copyfile(source_path, destination)
        else:
            destination = source_path.resolve()

        asset_id = str(uuid4())
        self._connection.execute(
            """
            INSERT INTO assets (
                asset_id, channel_id, kind, path, sha256, byte_size, licence,
                source, meta, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id,
                scope.channel_id,
                kind,
                str(destination),
                digest,
                destination.stat().st_size,
                licence,
                source,
                json.dumps(meta or {}, sort_keys=True),
                iso(utcnow()),
            ),
        )
        self._connection.commit()
        return self.get(scope, asset_id)

    def get(self, scope: ChannelScope, asset_id: str) -> Asset:
        row = self._connection.execute(
            "SELECT * FROM assets WHERE asset_id = ? AND channel_id = ?",
            (asset_id, scope.channel_id),
        ).fetchone()
        if row is None:
            raise PlatformError(f"Asset '{asset_id}' does not exist in this channel.")
        return _row_to_asset(row)

    def list_assets(
        self,
        scope: ChannelScope,
        *,
        kind: str | None = None,
        limit: int = 200,
    ) -> list[Asset]:
        if kind is None:
            rows = self._connection.execute(
                "SELECT * FROM assets WHERE channel_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (scope.channel_id, limit),
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM assets WHERE channel_id = ? AND kind = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (scope.channel_id, kind, limit),
            ).fetchall()
        return [_row_to_asset(row) for row in rows]

    def usage(self, scope: ChannelScope) -> dict[str, Any]:
        rows = self._connection.execute(
            "SELECT kind, COUNT(*) AS total, SUM(byte_size) AS bytes "
            "FROM assets WHERE channel_id = ? GROUP BY kind",
            (scope.channel_id,),
        ).fetchall()
        return {
            row["kind"]: {"count": int(row["total"]), "bytes": int(row["bytes"] or 0)}
            for row in rows
        }

    def require_usable(self, scope: ChannelScope, asset_id: str) -> Asset:
        asset = self.get(scope, asset_id)
        if not Path(asset.path).is_file():
            raise PlatformError(f"Asset file is missing from storage: {asset.path}")
        return asset


def _row_to_asset(row: sqlite3.Row) -> Asset:
    import json

    return Asset(
        asset_id=row["asset_id"],
        channel_id=row["channel_id"],
        kind=row["kind"],
        path=row["path"],
        sha256=row["sha256"],
        byte_size=int(row["byte_size"]),
        licence=row["licence"],
        source=row["source"],
        meta=json.loads(row["meta"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )
