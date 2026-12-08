"""Bounded conversation memory for the Telegram intelligent assistant.

Each Telegram chat/user pair gets its own isolated memory. History is
bounded to prevent unlimited transcript replay, and no secrets or raw
credentials are stored.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ConversationTurn:
    role: str  # "user" or "assistant"
    content: str
    timestamp: str = ""


class TelegramConversationMemory:
    """Per-chat/user bounded memory."""

    def __init__(self, max_turns: int = 12) -> None:
        if max_turns <= 0:
            raise ValueError("max_turns must be positive.")
        self.max_turns = max_turns
        self._stores: dict[str, deque[ConversationTurn]] = {}
        self._metadata: dict[str, dict[str, Any]] = {}

    @staticmethod
    def key(chat_id: str, user_id: str) -> str:
        if not chat_id or not user_id:
            raise ValueError("chat_id and user_id are required.")
        return f"{chat_id}:{user_id}"

    def get(self, chat_id: str, user_id: str) -> list[ConversationTurn]:
        return list(self._stores.get(self.key(chat_id, user_id), ()))

    def add_user(self, chat_id: str, user_id: str, content: str, timestamp: str = "") -> None:
        self._add(chat_id, user_id, "user", content, timestamp)

    def add_assistant(self, chat_id: str, user_id: str, content: str, timestamp: str = "") -> None:
        self._add(chat_id, user_id, "assistant", content, timestamp)

    def _add(self, chat_id: str, user_id: str, role: str, content: str, timestamp: str) -> None:
        if role not in {"user", "assistant"}:
            raise ValueError("role must be user or assistant.")
        key = self.key(chat_id, user_id)
        store = self._stores.setdefault(key, deque(maxlen=self.max_turns))
        store.append(ConversationTurn(role=role, content=content, timestamp=timestamp))
        self._stores[key] = store

    def history(self, chat_id: str, user_id: str) -> list[dict[str, str]]:
        return [{"role": t.role, "content": t.content} for t in self.get(chat_id, user_id)]

    def clear(self, chat_id: str, user_id: str) -> None:
        self._stores.pop(self.key(chat_id, user_id), None)
        self._metadata.pop(self.key(chat_id, user_id), None)

    def clear_all(self) -> None:
        self._stores.clear()
        self._metadata.clear()

    def set_metadata(self, chat_id: str, user_id: str, **values: Any) -> None:
        key = self.key(chat_id, user_id)
        self._metadata.setdefault(key, {}).update(values)

    def get_metadata(self, chat_id: str, user_id: str) -> dict[str, Any]:
        return dict(self._metadata.get(self.key(chat_id, user_id), {}))

    def conversation_id(self, chat_id: str, user_id: str) -> str:
        return f"telegram:{chat_id}:{user_id}"


class UpdateDeduplicator:
    """Bounded set of processed Telegram update IDs."""

    def __init__(self, capacity: int = 10000) -> None:
        self.capacity = capacity
        self._seen: set[int] = set()
        self._order: list[int] = []

    def is_duplicate(self, update_id: int) -> bool:
        return update_id in self._seen

    def mark(self, update_id: int) -> None:
        if update_id in self._seen:
            return
        self._seen.add(update_id)
        self._order.append(update_id)
        if len(self._order) > self.capacity:
            old = self._order.pop(0)
            self._seen.discard(old)
