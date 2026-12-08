# Cloudflare delivery for manual publishing packages

Manual publishing mode keeps production on the platform and uses Cloudflare for
secure delivery only.

| Responsibility | Where |
| --- | --- |
| research, evidence, script, narration, thumbnails, render, QC | production platform (local/worker hosts) |
| package construction for the correct channel | `shadow_platform/manual_publishing.py` |
| package storage, signed links, Telegram handoff | `cloudflare/shadow-files` Worker + R2 `shadow-files-publishing` |
| publication decision | the owner, by hand in YouTube Studio |

Autonomous YouTube publishing stays off: `YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED`
defaults to `false`, the platform gate refuses before any credential or token
refresh, and the Worker refuses `/v1/publish`.

## Platform configuration

Two variables switch a package from direct-to-Telegram delivery to the Worker
handoff. When they are absent nothing changes.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SHADOW_CLOUDFLARE_PUBLISHING_URL` | unset | Worker base URL, e.g. `https://shadow-files.<account>.workers.dev` |
| `SHADOW_CLOUDFLARE_PUBLISHING_SECRET` | unset | shared HMAC secret; must equal the Worker's `SHADOW_WORKER_SECRET` (secret, never logged) |
| `SHADOW_CLOUDFLARE_LINK_TTL_SECONDS` | `604800` | lifetime of the Worker's signed download links |

With the Worker configured the platform does **not** need the Telegram bot
token: the Worker holds `TELEGRAM_TOKEN`/`TELEGRAM_CHAT_ID`. The existing
`SHADOW_TELEGRAM_*` variables remain supported for direct delivery.

## Flow

1. Production finishes and QC passes; the publication is recorded.
2. `ManualPublishingService.prepare` builds the package for that channel and
   sets `PACKAGE_READY`.
3. `ManualPublishingService.deliver` (Cloudflare mode):
   `POST /v1/packages` (idempotent), then `PUT …/files/video` and
   `PUT …/files/thumbnail` (simple PUT for files up to 50 MiB, R2 multipart
   with 32 MiB parts above that) only when the stored digest differs, then
   `POST /v1/packages/{id}/deliver`.
4. The Worker stores the objects, sends the video as a document (or signed
   links when it exceeds the Telegram limit), the thumbnail as photo and
   document, and the complete metadata text.
5. The platform maps the result onto the existing lifecycle and persists the
   confirmed message ids, delivery method and links.

## Lifecycle mapping

| Worker `delivery.status` | Platform package status |
| --- | --- |
| `PACKAGE_READY` | `PACKAGE_READY` |
| `TELEGRAM_DELIVERY_PENDING` | `TELEGRAM_DELIVERY_PENDING` |
| `MANUAL_PUBLICATION_PENDING` | `TELEGRAM_DELIVERED` → `MANUAL_PUBLICATION_PENDING` (both persisted and audited) |
| `TELEGRAM_DELIVERY_FAILED` | `TELEGRAM_DELIVERY_FAILED` with the Worker's error code |

A delivered package never marks the YouTube publication as published:
`publications.status` stays `AWAITING_APPROVAL` with `youtube_video_id = NULL`
until the owner records the outcome with `package --action mark-published`.

## Channel isolation

Every object key, signature, Worker read and delivery is scoped by the channel
slug (`shadow-files` or `football`). A package created for one channel cannot be
read, downloaded or delivered through the other channel slug; the Worker answers
`404 package_not_found`. The platform additionally scopes package reads by
`channel_id`, so a package id alone is never enough.

## Failure and retry behaviour

| Situation | Result |
| --- | --- |
| Worker unreachable or URL wrong | package `TELEGRAM_DELIVERY_FAILED` with `Cloudflare Worker at … is unreachable … The package is kept for retry.`; render and publication untouched |
| Wrong shared secret | `TELEGRAM_DELIVERY_FAILED`, error names `HTTP 401` only; the secret never appears |
| Telegram refusal | `TELEGRAM_DELIVERY_FAILED` with the Worker code (`telegram_refused`); confirmed parts kept |
| Retry | `package --action retry --package <ID>` sends only unconfirmed parts and does not re-upload an unchanged video |
| Duplicate delivery | the Worker returns `duplicate: true` and sends nothing; forced re-send needs `{"force": true}` |

## Verification

| Check | Result |
| --- | --- |
| Worker unit suite (`node --test`) | 17 tests OK: auth/replay, checksums, size/type limits, signed links and expiry, cross-channel rejection, duplicate delivery, partial-failure retry, oversized fallback, `/v1/publish` refusal, no token leakage, multipart init/part/complete/abort/resume, idempotent parts |
| Real workerd smoke (`scripts/workerd_smoke.py`, `wrangler dev --local`, real local R2 binding) | 9/9 checks: health, package create, upload+status, delivery with 4 Telegram calls, signed download byte-identical, expired/tampered links `403`, duplicate delivery sends 0, channel isolation, no token/secret in responses or Worker log |
| Multipart integration (`scripts/multipart_upload_integration.py` + `scripts/upload_file_integration.py`, `wrangler dev --local`, real local R2) | 112 MiB payload, 4 parts of 32/32/32/16 MiB: interrupt after 2 parts, resume and reuse accepted parts, idempotent part retry, completion, SHA-256 match, package/channel isolation; `upload_file()` exercised directly (13/13 checks) |
| Platform client suite (`tests/test_platform_cloudflare_publishing.py`) | 10 tests OK against a local Worker-contract server: lifecycle mapping, retry without re-upload, Worker failure, unreachable blocker, both channels isolated, `mark_published` does not touch the publication |
| Manual-publishing regression | 12 tests OK (direct Telegram path unchanged) |
| Full suite | 573 tests OK |

## Deployment status

**Not deployed.** The development environment has no Cloudflare credentials
(`wrangler whoami` → not authenticated, no `CLOUDFLARE_API_TOKEN`), so the
Worker code, tests and configuration are committed but the production Worker
still runs its previous code.

Owner actions to deploy:

```bash
cd cloudflare/shadow-files
npx wrangler login                     # or set CLOUDFLARE_API_TOKEN
npx wrangler deploy                    # updates the existing "shadow-files" Worker
npx wrangler secret put SHADOW_WORKER_SECRET   # same value as the platform
```

Then verify `GET https://shadow-files.<account>.workers.dev/health` reports
`mode: manual`, `bucket_bound: true`, `telegram_configured: true`, and set
`SHADOW_CLOUDFLARE_PUBLISHING_URL`/`_SECRET` on the production host before the
next package.

Existing bindings and secrets (`TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`,
`GITHUB_OWNER`, `GITHUB_REPO`, `GITHUB_TOKEN`) are preserved; no value is read or
changed by this work. The R2 binding is `PUBLISHING_BUCKET` →
`shadow-files-publishing`; no D1 database, queue or workflow is created.

## Limitations

- **No real Telegram message was sent and no Cloudflare deployment was
  performed** in this environment: both require credentials that are not
  present. The evidence above comes from real workerd with a local R2 and a
  fake Bot API double.
- Simple uploads are single `PUT`s bounded by Worker memory
  (`MAX_UPLOAD_BYTES`, 100 MiB default). Files above the client's 50 MiB
  threshold use R2 multipart uploads with 32 MiB parts, initiated and resumed
  through the Worker; abandoned uploads are aborted by the hourly scheduler
  after 24 hours. The 100 MiB default ceiling applies to the simple path.
- Delivery state is stored per package in R2; there is no cross-package query
  surface (the platform database remains the index).
- No inbound webhook or queue: the platform reads status synchronously after
  delivery and on `package --action status`.
- YouTube upload, OAuth and resumable uploads remain in the codebase and remain
  inactive while the flag is false.
