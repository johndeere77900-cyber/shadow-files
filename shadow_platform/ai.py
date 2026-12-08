"""Cloudflare-backed AI chat client for the Shadow Files Telegram assistant.

The production application never calls a model directly. It sends a bounded,
authenticated request to the separately deployed Cloudflare AI service and
treats the model output as untrusted data.

Contract (server to server):

  POST /v1/ai/chat
  Headers:
    Content-Type: application/json
    X-Shadow-Timestamp: <unix seconds>
    X-Shadow-Signature: <hex HMAC-SHA256>

  Request body:
    {
      "conversation_id": str,
      "message": str,
      "history": [{"role": "user"|"assistant", "content": str}, ...],
      "metadata": {"update_id": int?, "locale": str?, "channel": str?}
    }

  Response body:
    {
      "ok": bool,
      "answer": str,
      "sources": [{"id": str, "title": str, "reference": str?}, ...],
      "conversation_id": str,
      "actions": [{"name": str, "description": str, "requires_confirmation": bool}, ...],
      "requires_confirmation": bool
    }
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any


class AIServiceError(Exception):
    """Raised when the Cloudflare AI service cannot be reached or refuses a request."""


@dataclass(frozen=True)
class AIChatSettings:
    endpoint: str
    secret: str = field(repr=False)
    timeout: float = 30.0
    max_history_turns: int = 12
    max_message_chars: int = 4000
    max_response_chars: int = 12000
    max_request_bytes: int = 64 * 1024

    @property
    def configured(self) -> bool:
        return bool(self.endpoint.strip() and self.secret.strip())

    @classmethod
    def from_env(cls) -> "AIChatSettings | None":
        import os

        endpoint = (
            os.getenv("SHADOW_AI_SERVICE_URL")
            or os.getenv("SHADOW_CLOUDFLARE_AI_URL")
            or os.getenv("SHADOW_AI_URL")
            or ""
        ).strip()
        secret = (
            os.getenv("SHADOW_AI_SERVICE_SECRET")
            or os.getenv("SHADOW_CLOUDFLARE_AI_SECRET")
            or os.getenv("SHADOW_AI_SECRET")
            or ""
        ).strip()
        if not endpoint or not secret:
            return None
        try:
            timeout = float(os.getenv("SHADOW_AI_TIMEOUT_SECONDS", "30"))
        except (TypeError, ValueError):
            timeout = 30.0
        def _env_int(name: str, default: int) -> int:
            raw = os.getenv(name)
            if raw is None or not str(raw).strip():
                return default
            try:
                return int(str(raw).strip())
            except (TypeError, ValueError):
                return default
        return cls(
            endpoint=endpoint,
            secret=secret,
            timeout=timeout,
            max_history_turns=_env_int("SHADOW_AI_MAX_HISTORY_TURNS", 12),
            max_message_chars=_env_int("SHADOW_AI_MAX_MESSAGE_CHARS", 4000),
            max_response_chars=_env_int("SHADOW_AI_MAX_RESPONSE_CHARS", 12000),
        )


@dataclass(frozen=True)
class AIChatSource:
    identifier: str
    title: str
    reference: str | None = None


@dataclass(frozen=True)
class AIChatAction:
    name: str
    description: str
    requires_confirmation: bool = True


@dataclass(frozen=True)
class AIChatResponse:
    ok: bool
    answer: str
    sources: list[AIChatSource]
    conversation_id: str
    actions: list[AIChatAction]
    requires_confirmation: bool
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


class CloudflareAIChatClient:
    """Authenticated client for the Cloudflare AI chat endpoint."""

    def __init__(self, settings: AIChatSettings, *, timeout: float | None = None) -> None:
        if not settings.configured:
            raise AIServiceError("AI service is not configured.")
        self.settings = settings
        self._timeout = timeout if timeout is not None else settings.timeout
        self._base = settings.endpoint.rstrip("/")

    @classmethod
    def from_env(cls) -> "CloudflareAIChatClient | None":
        settings = AIChatSettings.from_env()
        if settings is None:
            return None
        return cls(settings)

    def chat(
        self,
        *,
        conversation_id: str,
        message: str,
        history: list[dict[str, str]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AIChatResponse:
        if not conversation_id:
            raise AIServiceError("conversation_id is required.")
        if not message or not message.strip():
            raise AIServiceError("message is required.")
        if len(message) > self.settings.max_message_chars:
            raise AIServiceError("message exceeds the maximum allowed length.")

        bounded_history = list(history or [])[-self.settings.max_history_turns :]
        normalized_history = []
        for item in bounded_history:
            role = item.get("role")
            content = item.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str):
                continue
            if len(content) > self.settings.max_message_chars:
                content = content[: self.settings.max_message_chars]
            normalized_history.append({"role": role, "content": content})

        body_obj = {
            "conversation_id": conversation_id,
            "message": message.strip(),
            "history": normalized_history,
            "metadata": metadata or {},
        }
        body_bytes = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")
        if len(body_bytes) > self.settings.max_request_bytes:
            raise AIServiceError("request exceeds the maximum allowed size.")

        path = "/v1/ai/chat"
        timestamp = str(int(time.time()))
        body_hash = _sha256_hex(body_bytes)
        canonical = "\n".join(["POST", path, timestamp, body_hash])
        signature = _hmac_hex(self.settings.secret, canonical)

        url = self._base + path
        request = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Shadow-Timestamp": timestamp,
                "X-Shadow-Signature": signature,
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read(self.settings.max_response_chars + 1024)
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                detail = exc.read(512).decode("utf-8", errors="replace")
            except Exception:
                detail = ""
            if code == 401 or code == 403:
                raise AIServiceError("AI service rejected the request (unauthorized).")
            if code == 429:
                raise AIServiceError("AI service rate limit exceeded.")
            raise AIServiceError(f"AI service returned HTTP {code}.")
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", exc))
            if "timed out" in reason.lower() or "timeout" in reason.lower():
                raise AIServiceError("AI service request timed out.")
            raise AIServiceError(f"AI service unreachable: {reason}")
        except TimeoutError:
            raise AIServiceError("AI service request timed out.")

        if len(raw) > self.settings.max_response_chars + 1024:
            raise AIServiceError("AI service response exceeds the maximum allowed size.")

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AIServiceError("AI service returned invalid JSON.") from exc

        if not isinstance(payload, dict):
            raise AIServiceError("AI service returned an invalid response.")
        if payload.get("ok") is not True:
            error = payload.get("error") or "unknown error"
            raise AIServiceError(f"AI service error: {error}")

        answer = payload.get("answer")
        if not isinstance(answer, str):
            raise AIServiceError("AI service response missing a valid answer.")
        if len(answer) > self.settings.max_response_chars:
            answer = answer[: self.settings.max_response_chars]

        conversation_id_out = payload.get("conversation_id")
        if not isinstance(conversation_id_out, str) or not conversation_id_out:
            conversation_id_out = conversation_id

        sources_raw = payload.get("sources") or []
        sources: list[AIChatSource] = []
        if isinstance(sources_raw, list):
            for item in sources_raw[:20]:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or item.get("document_id") or "")
                title = str(item.get("title") or item.get("name") or "")
                reference = item.get("reference")
                if reference is not None:
                    reference = str(reference)
                if sid or title:
                    sources.append(AIChatSource(identifier=sid, title=title, reference=reference))

        actions_raw = payload.get("actions") or []
        actions: list[AIChatAction] = []
        if isinstance(actions_raw, list):
            for item in actions_raw[:20]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                description = str(item.get("description") or "")
                requires_confirmation = bool(item.get("requires_confirmation", True))
                if name:
                    actions.append(
                        AIChatAction(
                            name=name,
                            description=description,
                            requires_confirmation=requires_confirmation,
                        )
                    )

        requires_confirmation = bool(payload.get("requires_confirmation", False))

        return AIChatResponse(
            ok=True,
            answer=answer,
            sources=sources,
            conversation_id=conversation_id_out,
            actions=actions,
            requires_confirmation=requires_confirmation,
            raw=payload,
        )


# Backwards/alternate names used by callers and tests.
AIChatClient = CloudflareAIChatClient
CloudflareAIClient = CloudflareAIChatClient
AIServiceClient = CloudflareAIChatClient
