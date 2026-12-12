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

## Production dispatch (Telegram → GitHub Actions)

Production requests detected in conversation are dispatched to the
`Shadow Files Telegram Production` workflow
(`.github/workflows/telegram_production.yml`) by the Cloudflare
`shadow-files` Worker via GitHub's `workflow_dispatch` API. The workflow
runs the existing `shadow_platform` engine (`Orchestrator.produce()`)
through `app.telegram_production` and reports completion through the
authenticated callback `POST /v1/production/callback`.

Inputs: `request_id`, `telegram_update_id`, `chat_id`, `user_id`,
`conversation_id`, `message`, `operation`, `channel`.

### Channel routing

Production requests are routed before the language model by a deterministic
application resolver (`shadow_platform/channel_routing.py` in Python and the
same rules in the Worker). The same words therefore always select the same
channel.

| Owner says | Channel |
| --- | --- |
| "Make a video for Shadow Files." | `shadow-files` |
| "Create a new Shadow Files video." | `shadow-files` |
| "Make a video for my main channel." | `shadow-files` |
| "Make a video for football." | `football` |
| "Create a football video." | `football` |
| "Make a video for Shadow Files Football." | `football` |
| "Make a video for the football channel." | `football` |
| "Make a video for Football Odessa." | `football` |
| "Make a video for Shadow Files about the history of football." | `shadow-files` |

Rules:

- an explicit channel phrase always wins over a topic mention;
- "Football Odessa" is a football-channel phrase, not a place lookup;
- a topic mention alone ("a video about football") is not a channel choice;
- the channel chosen earlier in the conversation is reused for a follow-up
  request that names no channel;
- when nothing establishes a channel, the assistant asks one question
  ("Which channel should I use: Shadow Files or Shadow Files Football?") and
  keeps the request. The next message that names a channel runs that saved
  request.

The resolved slug is stored on the durable request record, passed to the
workflow, claimed by the runner and stored in the project, package and R2
path. A suspended or unknown channel fails closed.

Concurrency is keyed by `request_id`. The workflow fails closed unless
`SHADOW_TELEGRAM_AUTHORIZED_CHAT_ID` and `SHADOW_TELEGRAM_AUTHORIZED_USER_ID`
are configured and the request identity matches. Message content is data
only, never a shell command.

### Callback contract

`POST /v1/production/callback` (HMAC-SHA256 over
`POST\n/v1/production/callback\n<ts>\n<sha256(body)>`, timestamp in unix
seconds, 300-second replay window). Event types: `progress`, `completed`,
`failed`.

```json
{
  "event": "completed",
  "request_id": "...",
  "telegram_update_id": "...",
  "conversation_id": "telegram:<chat_id>:<user_id>",
  "chat_id": "...",
  "user_id": "...",
  "detail": "...",
  "progress": {"stage": "production", "percent": 10},
  "result": {
    "job_id": "...",
    "project_id": "...",
    "package_id": "...",
    "package_status": "MANUAL_PUBLICATION_PENDING",
    "channel": "shadow-files",
    "verified": true
  }
}
```

### Durable request state and idempotency

The Worker writes a durable request record to
`production/<request_id>/request.json` before it calls the GitHub dispatch
API. A repeated `request_id` returns `accepted: false, duplicate: true` and
does not dispatch again. A repeated Telegram update is also deduplicated
through `production/updates/<chat_id>/<update_id>.json`, so a new request id
for the same update is a duplicate too. A live lease blocks a second run; an
expired lease allows the same request to be dispatched again so an
interrupted run resumes.

The runner claims the request before any work:

- `POST /v1/production/requests/{request_id}/claim` returns `proceed`,
  `resume` or `skip`. `skip` means the request is terminal or another run
  holds the lease; the runner exits without a new job.
- `POST /v1/production/requests/{request_id}/progress` binds the channel,
  project id and package id to the request. Values are forward-only.
- `GET /v1/production/requests/{request_id}` returns the record.

These routes use the same HMAC convention as the callback. The engine
database is cached under `shadow-files-production-state-<request_id>`, so a
resumed run reuses the same project instead of creating a second one. If the
record already holds a package id, the runner never calls `produce()` again.

### Completion verification

The Worker stores events durably under `production/<request_id>.json` and
returns `duplicate: true` for a repeated event. A `completed` event is
verified from the stored package, not from `result.verified`:

- the request record must exist and belong to the same chat/user;
- the package id and channel must match the request record;
- `packages/<channel>/<package_id>/metadata.json` must exist and its
  `package_id`, `channel.slug` and `project_id` must match;
- `delivery.status` must be `TELEGRAM_DELIVERED` or
  `MANUAL_PUBLICATION_PENDING`;
- the `video` and `thumbnail` files must be recorded with a sha256, a size
  and an existing R2 object of that size.

Terminal states are forward-only: `progress` or `failed` cannot downgrade a
completed request, and `completed` after `failed` is refused with 409. Only a
real transition to `completed`/`failed` notifies Telegram; no signed tokens
are logged. Autonomous publishing remains false throughout; completion means
a review package is ready.

### GitHub dispatch diagnostics

A rejected workflow dispatch keeps its real cause in the request record:
`error` (for example `github_dispatch_forbidden`), `error_detail` (GitHub's
own sanitized `message`), `github_status`, `github_workflow` and `github_ref`.
A configured workflow path is reduced to its file name before it is sent.
Permanent statuses (400, 401, 403, 404, 409, 422, 429) are returned to the
caller instead of every failure becoming one generic code.

`GET /v1/production/diagnostics` uses the same HMAC convention and returns a
read-only report: whether the owner, repo, token, bucket, callback secret and
Telegram values are configured; the repository and workflow status codes; the
workflow path and state; the ref status; and the token scope names. It never
returns a secret value.

### Research ingestion

Before the preflight, the runner ingests the approved sources for the resolved
channel from the repository (`research/sources/<channel-slug>/*.md`). The
sources are version-controlled, so a fresh GitHub Actions machine gets real,
attributed research without depending on a cache that can be evicted.
Ingestion is idempotent and channel scoped. See
[RESEARCH_INGESTION.md](RESEARCH_INGESTION.md).

### Production preflight

The runner checks `video.render` (FFmpeg), `image.compose` (Pillow) and the
channel's research baseline before it starts production. A missing capability
or an empty research library fails the request with a precise reason instead
of a long render that cannot finish. A run with no local voice model renders a
silent review video and says so; it does not claim narration.

## Authoritative production path

Cloudflare is the single authoritative Telegram ingress and message-processing
path. The deployed `shadow-files` Worker receives Telegram updates at
`/v1/telegram/webhook`, verifies `X-Telegram-Bot-Api-Secret-Token`, and handles:

- `/start` and `/help` directly.
- ordinary text messages and edited messages through the `shadow-files-ai`
  Worker via the `AI_SERVICE` service binding.
- `confirm:<channel>:<package_id>` callback queries through the existing
  validated confirmation path.

The Worker signs AI requests with HMAC-SHA256 over
`POST\n/v1/ai/chat\n<timestamp>\n<sha256(body)>` using
`SHADOW_AI_SERVICE_SECRET` (or compatible aliases). It does not send local
history to the AI Worker, so the AI Worker's seven-day stored conversation
history and Vectorize retrieval remain authoritative. Stable conversation IDs
are `telegram:<chat_id>:<user_id>`.

The Python `app/telegram/__main__.py` entry point is a separate local /
development adapter using long-polling. It must not be started alongside the
production webhook and must not register a second webhook or polling loop in
production. It reuses the same assistant, memory, tool and confirmation logic
for local testing only.

## Webhook lifecycle

- Telegram is configured once with `setWebhook` pointing at
  `/v1/telegram/webhook` and a `secret_token`. The scheduled bootstrap must be
  idempotent: it must not overwrite a healthy registration or rebuild the
  knowledge index unnecessarily.
- Updates are deduplicated by `update_id` in-memory per isolate. A failed AI
  call or Telegram send releases the dedup key so the update can be retried
  without being permanently skipped.
- Unauthorized chats are ignored without leaking details.

## Tool boundaries

Only these application operations are exposed to the assistant:

- `inspect_package_metadata` (read-only)
- `check_upload_status` (read-only)
- `check_publishing_status` (read-only)
- `retrieve_documentation` (grounded in indexed Shadow Files knowledge)
- `prepare_publishing_action` (review payload only)
- `dispatch_production` (starts a review-package production; never publishes)

Model output never executes SQL, code, HTTP requests or publishing. Package IDs,
channel names and callback data from model output are never trusted without
application validation. Actual publishing requires the existing validated
`confirm:<channel>:<package_id>` callback with chat, user, package, channel and
message-id matching.

## Reliability and safety

- Telegram messages are split to stay within the 4096-character limit.
- Failed AI calls do not permanently consume update deduplication keys.
- Telegram send failures are surfaced and allow retry without duplicate
  responses where possible.
- Tokens, HMAC secrets, private user data and full sensitive payloads are not
  logged.
- Autonomous publishing remains disabled; `/v1/publish` is refused.
