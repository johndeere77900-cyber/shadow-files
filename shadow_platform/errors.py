"""Shared Shadow Files platform errors."""

from __future__ import annotations


class PlatformError(RuntimeError):
    """Base error for platform failures."""


class ConfigurationError(PlatformError):
    """Raised when configuration is missing or invalid."""


class ChannelError(PlatformError):
    """Raised for channel lifecycle problems."""


class ChannelNotFound(ChannelError, KeyError):
    """Raised when a channel id does not exist."""

    def __str__(self) -> str:  # KeyError repr spoils messages
        return str(self.args[0]) if self.args else "channel not found"


class ChannelNotOperational(ChannelError):
    """Raised when an operation targets a suspended or archived channel."""


class ChannelIsolationError(PlatformError):
    """Raised when a record is accessed from the wrong channel scope."""


class MigrationFailure(PlatformError):
    """Raised when a platform migration cannot be applied."""


class CapabilityUnavailable(PlatformError):
    """Raised when an explicitly requested local capability is absent.

    Shadow Files never substitutes a paid hosted service for a missing
    local capability; it reports the gap instead.
    """


class StorageError(PlatformError):
    """Raised for storage adapter failures."""


class JobError(PlatformError):
    """Raised for job queue contract violations."""


class QualityGateError(PlatformError):
    """Raised when a production fails a mandatory quality gate."""


class PublicationError(PlatformError):
    """Raised when publication is attempted without permission."""
