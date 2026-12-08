# Shadow Files publishing Worker

Cloudflare integration for **manual publishing mode**. The Python production
platform renders, narrates and quality-checks a video, then hands the finished
package to this Worker. The Worker stores it in R2, issues time-limited signed
download links and sends it to the owner's Telegram chat for manual publication.

The Worker never renders media, never runs FFmpeg/Piper and **never uploads to
YouTube**. Autonomous publication stays disabled in the platform
(`YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=false`) and `/v1/publish` is refused
here as well.

## Layout

| Path | Purpose |
| --- | --- |
| `src/index.js` | the Worker: routing, HMAC auth, R2 storage, signed links, Telegram handoff |
| `test/worker.test.mjs` | 17 runtime tests against an in-memory R2 and a Telegram stub (`node --test`) |
| `scripts/workerd_smoke.py` | end-to-end smoke test in real workerd (via `wrangler dev --local`) with a fake Bot API |
| `scripts/multipart_upload_integration.py` | 112 MiB multipart upload integration in real workerd with local R2 (lower-level API) |
| `scripts/upload_file_integration.py` | 112 MiB multipart upload integration exercising the public `upload_file()` method |
| `wrangler.jsonc` | Worker name, compatibility date, R2 binding `PUBLISHING_BUCKET` → `shadow-files-publishing` |

## Bindings and configuration

Bindings and secrets are configured outside the repository. **Names only** —
values are never read, printed or committed here.

| Name | Kind | Purpose |
| --- | --- | --- |
| `PUBLISHING_BUCKET` | R2 binding → `shadow-files-publishing` | package objects |
| `SHADOW_WORKER_SECRET` | secret | shared HMAC secret for the production platform |
| `SHADOW_LINK_SECRET` | optional secret | signed-link key; defaults to a key derived from `SHADOW_WORKER_SECRET` |
| `TELEGRAM_TOKEN` | existing secret | Bot API token used for delivery (mapped internally; never echoed) |
| `TELEGRAM_CHAT_ID` | existing secret | authorised delivery chat |
| `TELEGRAM_API_BASE` | var | Bot API base (`https://api.telegram.org`; a local double for tests) |
| `MAX_UPLOAD_BYTES` | var | single-upload ceiling (default 100 MiB, bounded by Worker memory) |
| `LINK_TTL_SECONDS` | var | signed link lifetime (default 7 days) |
| `TELEGRAM_MAX_DOCUMENT_BYTES` | var | document limit before the signed-link fallback (default 50 MiB) |

`GITHUB_OWNER`, `GITHUB_REPO` and `GITHUB_TOKEN` are preserved untouched; this
Worker does not use them.

## HTTP API

Management routes are HMAC-authenticated. The signature is
`HMAC-SHA256(SHADOW_WORKER_SECRET, METHOD + "\n" + path + "\n" + timestamp + "\n" + sha256(body))`,
sent as `x-shadow-timestamp` and `x-shadow-signature`. A timestamp more than
300 seconds away from the Worker clock is rejected (`stale_timestamp`).

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | unauthenticated health: mode, bucket binding, Telegram configured (no secrets) |
| `POST` | `/v1/packages` | create/refresh a package record; idempotent per `(channel, package_id)` |
| `PUT` | `/v1/packages/{id}/files/{video\|thumbnail}?channel=…&filename=…` | upload one file with `x-shadow-sha256` (simple PUT, default ceiling 100 MiB) |
| `POST` | `/v1/packages/{id}/uploads/{video\|thumbnail}/init?channel=…` | initiate or resume a multipart upload (idempotent) |
| `PUT` | `/v1/packages/{id}/uploads/{video\|thumbnail}/parts/{n}?channel=…&upload_id=…` | upload one 32 MiB part with `x-shadow-sha256` (idempotent retry) |
| `GET` | `/v1/packages/{id}/uploads/{video\|thumbnail}?channel=…&upload_id=…` | list accepted parts for resume |
| `POST` | `/v1/packages/{id}/uploads/{video\|thumbnail}/complete?channel=…` | complete a multipart upload |
| `POST` | `/v1/packages/{id}/uploads/{video\|thumbnail}/abort?channel=…` | abort a multipart upload |
| `POST` | `/v1/packages/{id}/deliver?channel=…` | deliver the package to Telegram |
| `GET` | `/v1/packages?channel=…&package_id=…` | delivery status, confirmed message ids and signed links |
| `GET` | `/v1/packages/{id}/files/{kind}?channel=…&expires=…&sig=…` | signed, expiring download |
| `POST` | `/v1/publish` | always `403 autonomous_publishing_disabled` |

## Object keys

```
packages/<channel-slug>/<package-id>/metadata.json
packages/<channel-slug>/<package-id>/video/<original filename>
packages/<channel-slug>/<package-id>/thumbnail/<original filename>
```

The channel slug is part of every key, every signature and every delivery, so
one channel can never read, download or deliver another channel's package. The
original filename is preserved in object metadata and in the download's
`Content-Disposition`.

## Delivery semantics

- A delivery is successful only when Telegram answers `ok: true` with a numeric
  `message_id`; a file that reached R2 is never reported as delivered.
- Each confirmed part (`video`, `thumbnail_photo`, `thumbnail_document`,
  `metadata`) is persisted immediately. A retry sends only unconfirmed parts.
- A repeated delivery of a finished package returns `duplicate: true` and sends
  nothing; `{"force": true}` re-sends.
- Final state is `MANUAL_PUBLICATION_PENDING`; publishing to YouTube stays a
  manual, human action.
- A video above `TELEGRAM_MAX_DOCUMENT_BYTES` is not uploaded to Telegram; the
  Worker sends a message with signed, expiring links instead.
- Errors return a stable code (`telegram_refused`, `telegram_unreachable`,
  `checksum_mismatch`, …) and never contain the bot token or the shared secret.

## Local verification

```bash
npm install
npm test                       # 17 Worker tests (node --test)
python3 scripts/workerd_smoke.py   # real workerd + local R2 + fake Bot API
python3 scripts/multipart_upload_integration.py   # 112 MiB multipart (lower-level API)
python3 scripts/upload_file_integration.py        # 112 MiB via public upload_file()
npx wrangler dev --local       # interactive workerd session
```

`wrangler dev --local` provides a local R2 implementation; for delivery tests it
needs a `.dev.vars` file (git-ignored) with `SHADOW_WORKER_SECRET`,
`TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` and, to use a local double,
`TELEGRAM_API_BASE`.

The multipart integration scripts run entirely against local workerd and the
local R2 binding; they do not touch production Cloudflare, R2, Telegram or
YouTube and do not establish a production deployment.

## Deployment

Deployment needs the owner's Cloudflare credentials — none are available in the
development environment, so nothing here has been deployed.

```bash
npx wrangler login
npx wrangler deploy            # deploys to the existing "shadow-files" Worker
npx wrangler secret put SHADOW_WORKER_SECRET
```

The `shadow-files-publishing` bucket and the existing secrets are not created or
changed by the deploy; the Worker is bound to the bucket through
`wrangler.jsonc`.

## Limitations

- No YouTube publication, by design. `/v1/publish` is a hard refusal.
- Simple uploads are single `PUT` requests held in Worker memory; the ceiling
  is `MAX_UPLOAD_BYTES` (100 MiB default) because Workers have ~128 MiB of
  memory.
- Files above the client's 50 MiB threshold use R2 multipart uploads with
  32 MiB parts, initiated/resumed through the Worker and completed with
  server-recorded part metadata. Abandoned uploads are aborted by the hourly
  scheduler after 24 hours.
- Delivery state lives in the R2 metadata object, not in D1: there is no query
  across packages, only per-package reads. The platform database remains the
  source of truth for the lifecycle.
- No inbound webhook: the platform polls `GET /v1/packages` for status.

## Telegram webhook (authoritative assistant path)

The Worker is the single authoritative Telegram ingress. Telegram must be
configured once with `setWebhook` pointing at `/v1/telegram/webhook` with a
`secret_token` matching `TELEGRAM_WEBHOOK_SECRET`. The webhook handles:

- `/start` and `/help` directly.
- ordinary text and edited messages via the `AI_SERVICE` service binding to the
  private `shadow-files-ai` Worker (HMAC-authenticated `POST /v1/ai/chat`).
- `confirm:<channel>:<package_id>` callback queries through the existing
  validated confirmation path.

The Python `app/telegram/__main__.py` entry point is a separate local /
development adapter and must not run alongside this webhook.

Additional bindings/secrets for the assistant path:

| Name | Kind | Purpose |
| --- | --- | --- |
| `AI_SERVICE` | service binding → `shadow-files-ai` | private AI Worker |
| `SHADOW_AI_SERVICE_SECRET` | secret | HMAC secret for the AI Worker (aliases: `SHADOW_CLOUDFLARE_AI_SECRET`, `SHADOW_AI_SECRET`) |
| `SHADOW_AI_SERVICE_URL` | var/secret | optional direct AI Worker base URL (aliases: `SHADOW_CLOUDFLARE_AI_URL`, `SHADOW_AI_URL`) |
| `TELEGRAM_WEBHOOK_SECRET` | secret | Telegram webhook secret token |
