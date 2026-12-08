"""Explicit confirmation callback handling for manual publishing.

Confirms are tied to a specific user, chat, package and channel. Stale,
replayed and mismatched confirmations are rejected. No autonomous
publishing path is created.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ConfirmationResult:
    accepted: bool
    reason: str
    channel: str = ""
    package_id: str = ""
    duplicate: bool = False


class PublishingConfirmationValidator:
    def __init__(self) -> None:
        self._processed: set[str] = set()

    def validate(
        self,
        *,
        callback_id: str,
        chat_id: str,
        user_id: str,
        authorized_chat_id: str,
        authorized_user_id: str | None,
        channel: str,
        package_id: str,
        message_id: Any,
        known_message_ids: set[int] | None = None,
    ) -> ConfirmationResult:
        if not authorized_chat_id or chat_id != authorized_chat_id:
            return ConfirmationResult(False, "wrong_chat", channel, package_id)
        if authorized_user_id is not None and user_id != authorized_user_id:
            return ConfirmationResult(False, "wrong_user", channel, package_id)
        if not channel or not package_id:
            return ConfirmationResult(False, "invalid_reference", channel, package_id)
        if ":" in channel or ":" in package_id:
            # callback_data uses ':' separators; a malformed value is rejected.
            return ConfirmationResult(False, "invalid_reference", channel, package_id)
        if callback_id in self._processed:
            return ConfirmationResult(True, "already_processed", channel, package_id, duplicate=True)
        if known_message_ids is not None:
            try:
                mid = int(message_id)
            except (TypeError, ValueError):
                return ConfirmationResult(False, "message_mismatch", channel, package_id)
            if mid not in known_message_ids:
                return ConfirmationResult(False, "message_mismatch", channel, package_id)
        self._processed.add(callback_id)
        return ConfirmationResult(True, "accepted", channel, package_id)

    def is_processed(self, callback_id: str) -> bool:
        return callback_id in self._processed
