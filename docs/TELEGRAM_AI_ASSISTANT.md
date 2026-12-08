# Shadow Files Intelligent Telegram Assistant

## Scope

The application side of the standalone Telegram assistant lives in:

- `app/telegram/assistant.py` - conversation handling, command handling, AI orchestration, formatting.
- `app/telegram/conversation_memory.py` - bounded, per-chat/user isolated memory and update deduplication.
- `app/telegram/tools.py` - explicit allowlisted application tools.
- `app/telegram/confirmations.py` - manual publishing confirmation validation.
- `shadow_platform/ai.py` - authenticated client for the Cloudflare AI service.

## Cloudflare AI contract

Endpoint: `POST /v1/ai/chat`

Headers:

- `Content-Type: application/json`
- `X-Shadow-Timestamp: <unix seconds>`
- `X-Shadow-Signature: <hex HMAC-SHA256 over method, path, timestamp, body hash>`

Request body:

```json
{
  "conversation_id": "telegram:<chat_id>:<user_id>",
  "message": "user text",
  "history": [{"role": "user|assistant", "content": "..."}],
  "metadata": {"update_id": 123, "locale": "en", "chat_id": "123"}
}
```

Response body:

```json
{
  "ok": true,
  "answer": "assistant answer",
  "sources": [{"id": "doc-1", "title": "Title", "reference": "ref"}],
  "conversation_id": "telegram:...",
  "actions": [{"name": "prepare_publishing_action", "description": "...", "requires_confirmation": true}],
  "requires_confirmation": true
}
```

Authentication uses `SHADOW_AI_SERVICE_SECRET` (or `SHADOW_CLOUDFLARE_AI_SECRET` /
`SHADOW_AI_SECRET`) and `SHADOW_AI_SERVICE_URL` (or `SHADOW_CLOUDFLARE_AI_URL` /
`SHADOW_AI_URL`). The secret is never exposed to Telegram users or logs.

## Behaviour

- `/start` and `/help` are handled directly.
- Ordinary text messages are sent to the AI service with bounded history.
- Model output is treated as untrusted: answers are length-limited, sources/actions
  are rendered as text only, and no model-requested action executes automatically.
- Publishing preparation returns a review payload; execution requires an explicit
  confirmation callback tied to the correct user, chat, package and channel.
- Stale, replayed or mismatched confirmations are rejected.
- AI timeout, rate limit, invalid response and unavailable service produce a
  useful fallback message instead of crashing.
- Telegram message length limits are enforced by splitting into 4096-character chunks.
- Conversation memory is isolated by chat/user and bounded; no bot tokens, passwords
  or secrets are stored.

## Manual publishing

Autonomous publishing remains disabled. `YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=false`
must stay false. No automatic confirmation is performed.
