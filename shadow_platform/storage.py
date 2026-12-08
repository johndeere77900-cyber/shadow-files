"""Storage adapters.

Large media never lives inside relational tables. A local adapter is the
default; a remote adapter can be registered without changing callers.
"""

from __future__ import annotations

import hashlib
import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from shadow_platform.errors import StorageError


@dataclass(frozen=True)
class StoredObject:
    key: str
    path: Path
    sha256: str
    byte_size: int


class StorageAdapter(ABC):
    """Contract every storage backend must satisfy."""

    @abstractmethod
    def put_bytes(self, key: str, data: bytes) -> StoredObject: ...

    @abstractmethod
    def put_file(self, key: str, source: Path) -> StoredObject: ...

    @abstractmethod
    def open(self, key: str) -> BinaryIO: ...

    @abstractmethod
    def exists(self, key: str) -> bool: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...

    @abstractmethod
    def usage_bytes(self) -> int: ...


def _safe_key(key: str) -> str:
    cleaned = key.replace("\\", "/").strip("/")
    if not cleaned or ".." in cleaned.split("/"):
        raise StorageError(f"Unsafe storage key rejected: {key!r}")
    return cleaned


class LocalStorage(StorageAdapter):
    """Filesystem storage rooted at the platform storage directory."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        path = (self.root / _safe_key(key)).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            raise StorageError(f"Storage key escapes the storage root: {key!r}")
        return path

    def put_bytes(self, key: str, data: bytes) -> StoredObject:
        path = self._resolve(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return StoredObject(
            key=_safe_key(key),
            path=path,
            sha256=hashlib.sha256(data).hexdigest(),
            byte_size=len(data),
        )

    def put_file(self, key: str, source: Path) -> StoredObject:
        source = Path(source)
        if not source.is_file():
            raise StorageError(f"Source file does not exist: {source}")
        destination = self._resolve(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        digest = hashlib.sha256()
        with destination.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 256), b""):
                digest.update(chunk)
        return StoredObject(
            key=_safe_key(key),
            path=destination,
            sha256=digest.hexdigest(),
            byte_size=destination.stat().st_size,
        )

    def open(self, key: str) -> BinaryIO:
        path = self._resolve(key)
        if not path.is_file():
            raise StorageError(f"Stored object does not exist: {key}")
        return path.open("rb")

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def delete(self, key: str) -> None:
        path = self._resolve(key)
        if path.is_file():
            path.unlink()

    def usage_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
