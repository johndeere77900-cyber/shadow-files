"""Intelligent Telegram assistant for Shadow Files.

Handles ordinary conversation, /start, /help, AI-backed answers, safe
formatting, failure fallback and manual publishing preparation. The
assistant never executes publishing or other state changes directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

from app.telegram.conversation_memory import (
    TelegramConversationMemory,
    UpdateDeduplicator,
)
from app.telegram.messages import IncomingMessage, OutgoingMessage
from app.telegram.tools import TelegramAssistantTools
from shadow_platform.ai import CloudflareAIChatClient, AIServiceError
from shadow_platform.channel_routing import (
    CLARIFICATION_TEXT,
    channel_display_name,
    clarification_choice,
    resolve_channel_intent,
)

TELEGRAM_MESSAGE_LIMIT = 4096


@dataclass
class AssistantResponse:
    messages: list[OutgoingMessage]
    used_ai: bool = False
    failed: bool = False
    failure_reason: str | None = None


class TelegramAssistant:
    def __init__(
        self,
        *,
        ai_client: CloudflareAIChatClient | None = None,
        memory: TelegramConversationMemory | None = None,
        tools: TelegramAssistantTools | None = None,
        authorized_chat_id: str = "",
        authorized_user_id: str | None = None,
        update_dedup: UpdateDeduplicator | None = None,
        send: Callable[[OutgoingMessage], None] | None = None,
        max_message_chars: int = 4000,
    ) -> None:
        self.ai_client = ai_client
        self.memory = memory or TelegramConversationMemory()
        self.tools = tools or TelegramAssistantTools()
        self.authorized_chat_id = authorized_chat_id
        self.authorized_user_id = authorized_user_id
        self.update_dedup = update_dedup or UpdateDeduplicator()
        self.send = send
        self.max_message_chars = max_message_chars

    # ---------------------------------------------------------------- commands

    def handle_start(self, message: IncomingMessage) -> AssistantResponse:
        text = (
            "Shadow Files assistant is ready.\n"
            "Ask me about packages, uploads, publishing status or documentation.\n"
            "Publishing remains manual and requires explicit confirmation."
        )
        return self._single(message, text)

    def handle_help(self, message: IncomingMessage) -> AssistantResponse:
        text = (
            "Available commands:\n"
            "/start - start the assistant\n"
            "/help - show this help\n\n"
            "You can also send ordinary questions. I will answer using the "
            "configured Shadow Files knowledge service. Sensitive data is "
            "never stored in conversation memory."
        )
        return self._single(message, text)

    # ---------------------------------------------------------------- main

    def handle_message(
        self,
        message: IncomingMessage,
        *,
        update_id: int | None = None,
    ) -> AssistantResponse:
        if update_id is not None and self.update_dedup.is_duplicate(update_id):
            return AssistantResponse(messages=[], used_ai=False)
        if update_id is not None:
            self.update_dedup.mark(update_id)

        text = (message.text or "").strip()
        if not text:
            return self._single(message, "Please send a text message.")

        lowered = text.lower()
        if lowered.startswith("/start"):
            return self.handle_start(message)
        if lowered.startswith("/help"):
            return self.handle_help(message)

        if not self._authorized(message):
            return self._single(message, "This chat is not authorized.")

        # A previous production request waited for a channel. If this message
        # names one, run the saved request with that channel.
        pending = self.memory.get_metadata(
            message.chat_id, message.user_id
        ).get("pending_production")
        if pending:
            answer = clarification_choice(text) or resolve_channel_intent(text).slug
            if answer:
                return self._handle_production_request(
                    message,
                    str(pending),
                    update_id=update_id,
                    channel=answer,
                )

        if self._is_production_request(text):
            return self._handle_production_request(message, text, update_id=update_id)

        return self._answer_with_ai(message, text, update_id=update_id)

    def _authorized(self, message: IncomingMessage) -> bool:
        if self.authorized_chat_id and message.chat_id != self.authorized_chat_id:
            return False
        if self.authorized_user_id is not None and message.user_id != self.authorized_user_id:
            return False
        return True

    _PRODUCTION_KEYWORDS = (
        "make a video",
        "make video",
        "create a video",
        "create video",
        "produce a video",
        "produce video",
        "render a video",
        "new video",
        "video about",
        "documentary about",
        "want a video",
        "need a video",
        "a video for",
        "video for",
    )

    def _is_production_request(self, text: str) -> bool:
        lowered = (text or "").lower()
        return any(keyword in lowered for keyword in self._PRODUCTION_KEYWORDS)

    def _handle_production_request(
        self,
        message: IncomingMessage,
        text: str,
        *,
        update_id: int | None = None,
        channel: str | None = None,
    ) -> AssistantResponse:
        conversation_id = self.memory.conversation_id(message.chat_id, message.user_id)
        remembered = self.memory.get_metadata(
            message.chat_id, message.user_id
        ).get("channel")
        intent_slug = channel or resolve_channel_intent(
            text, remembered=remembered if isinstance(remembered, str) else None
        ).slug
        if not intent_slug:
            # Ask once, keep the request, and never guess.
            self.memory.set_metadata(
                message.chat_id, message.user_id, pending_production=text
            )
            return self._single(message, CLARIFICATION_TEXT)
        self.memory.set_metadata(
            message.chat_id,
            message.user_id,
            channel=intent_slug,
            pending_production=None,
        )
        # A repeated Telegram update must map to the same request id so the
        # dispatcher can deduplicate it durably.
        request_id = (
            f"tg-{message.chat_id}-{update_id}" if update_id is not None else None
        )
        result = self.tools.dispatch_production(
            request_id=request_id,
            chat_id=message.chat_id,
            user_id=message.user_id,
            conversation_id=conversation_id,
            message=text,
            operation="produce",
            channel=intent_slug,
        )
        if not result.ok:
            fallback = "I could not submit the production request. Please try again."
            return self._single(message, fallback, failed=True, reason=str(result.data.get("error")))
        request_id = result.data.get("request_id")
        reply = (
            f"Production request accepted (request {request_id}) "
            f"for {channel_display_name(intent_slug)}.\n"
            "The video will be produced and a review package will be sent "
            "when ready. No publication has been performed."
        )
        return self._single(message, reply)

    def _answer_with_ai(
        self,
        message: IncomingMessage,
        text: str,
        *,
        update_id: int | None = None,
    ) -> AssistantResponse:
        memory_key_chat = message.chat_id
        memory_key_user = message.user_id
        self.memory.add_user(memory_key_chat, memory_key_user, text, message.timestamp)

        if self.ai_client is None:
            fallback = (
                "The AI service is not configured. I can still help with "
                "manual publishing status if you provide a package and channel."
            )
            self.memory.add_assistant(memory_key_chat, memory_key_user, fallback, message.timestamp)
            return self._single(message, fallback, failed=True, reason="ai_not_configured")

        history = self.memory.history(memory_key_chat, memory_key_user)
        # Exclude the just-added user turn from history replay duplication.
        history_for_service = history[:-1]
        service_history = [{"role": t["role"], "content": t["content"]} for t in history_for_service]

        metadata = {
            "update_id": update_id,
            "locale": None,
            "chat_id": message.chat_id,
        }

        try:
            response = self.ai_client.chat(
                conversation_id=self.memory.conversation_id(memory_key_chat, memory_key_user),
                message=text,
                history=service_history,
                metadata=metadata,
            )
        except AIServiceError as exc:
            fallback = self._fallback_message(str(exc))
            self.memory.add_assistant(memory_key_chat, memory_key_user, fallback, message.timestamp)
            return self._single(message, fallback, failed=True, reason=str(exc))

        # Treat model output as untrusted: validate and format.
        answer = response.answer.strip()
        if not answer:
            answer = "I could not generate a useful answer. Please try again."

        # Append sources if present.
        if response.sources:
            source_lines = ["", "Sources:"]
            for source in response.sources[:10]:
                label = source.title or source.identifier
                if source.reference:
                    source_lines.append(f"- {label} ({source.reference})")
                else:
                    source_lines.append(f"- {label}")
            answer = answer + "\n" + "\n".join(source_lines)

        # Describe allowed actions without executing them.
        if response.actions:
            action_lines = ["", "Available actions (require confirmation):"]
            for action in response.actions[:10]:
                action_lines.append(f"- {action.name}: {action.description}")
            answer = answer + "\n" + "\n".join(action_lines)

        if response.requires_confirmation:
            answer = answer + "\n\nConfirmation is required before any state change."

        self.memory.add_assistant(memory_key_chat, memory_key_user, answer, message.timestamp)
        return self._single(message, answer, used_ai=True)

    def _fallback_message(self, reason: str) -> str:
        lowered = reason.lower()
        if "timeout" in lowered:
            return "The AI service timed out. Please try again in a moment."
        if "rate limit" in lowered:
            return "The AI service is busy. Please try again shortly."
        if "unauthorized" in lowered:
            return "The AI service is temporarily unavailable. Please contact the operator."
        if "unreachable" in lowered:
            return "The AI service is unreachable. Please try again later."
        return "I could not reach the AI service right now. Please try again later."

    # ---------------------------------------------------------------- helpers

    def _single(
        self,
        message: IncomingMessage,
        text: str,
        *,
        used_ai: bool = False,
        failed: bool = False,
        reason: str | None = None,
    ) -> AssistantResponse:
        chunks = self._split(text)
        messages = [
            OutgoingMessage(
                chat_id=message.chat_id,
                text=chunk,
                reply_to_message_id=message.message_id if idx == 0 else None,
            )
            for idx, chunk in enumerate(chunks)
        ]
        return AssistantResponse(messages=messages, used_ai=used_ai, failed=failed, failure_reason=reason)

    @staticmethod
    def _split(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
        if len(text) <= limit:
            return [text]
        chunks: list[str] = []
        current = ""
        for line in text.split("\n"):
            if len(current) + len(line) + 1 > limit:
                if current:
                    chunks.append(current)
                # Hard split very long lines.
                while len(line) > limit:
                    chunks.append(line[:limit])
                    line = line[limit:]
                current = line
            else:
                current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)
        return chunks

    # ---------------------------------------------------------------- publishing prep

    def prepare_publishing_review(
        self,
        *,
        message: IncomingMessage,
        channel: str,
        package_id: str,
        action: str = "prepare",
    ) -> AssistantResponse:
        result = self.tools.prepare_publishing_action(
            channel=channel, package_id=package_id, action=action
        )
        text = (
            f"Publishing review prepared for package {package_id} "
            f"({channel}).\n"
            f"Action: {action}\n"
            "No publication was performed. Explicit confirmation is required."
        )
        return self._single(message, text)

    def clear_conversation(self, chat_id: str, user_id: str) -> None:
        self.memory.clear(chat_id, user_id)


# Alternate names for compatibility with callers/tests.
IntelligentTelegramAssistant = TelegramAssistant
TelegramAIAssistant = TelegramAssistant
Assistant = TelegramAssistant
