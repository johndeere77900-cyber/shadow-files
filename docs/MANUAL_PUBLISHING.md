# Manual Publishing Mode — Telegram Publishing Packages

Manual publishing mode is the current operating mode for Shadow Files. The
platform still researches, scripts, narrates, produces, edits and renders
videos by itself. It does **not** upload to YouTube. Instead, each finished
production becomes a channel-specific **publishing package** delivered to the
owner's Telegram chat for manual publication.

Autonomous publishing is not deleted or disabled in code — it is switched off
by a single feature flag, and the whole OAuth, token-refresh, resumable-upload
and approval implementation remains in place for the day the flag is turned
back on.

## Feature flags and defaults

| Variable | Default | Meaning |
| --- | --- | --- |
| `YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED` | `false` | `false` = manual mode: no upload, no OAuth, package delivered to Telegram. `true` = the existing approved autonomous upload path. |
| `SHADOW_TELEGRAM_BOT_TOKEN` | unset | Bot token for the delivery chat. Never printed or logged. |
| `SHADOW_TELEGRAM_CHAT_ID` | unset | Target chat id (`SHADOW_TELEGRAM_AUTHORIZED_CHAT_ID` is also accepted). |
| `SHADOW_TELEGRAM_API_BASE` | `https://api.telegram.org` | Bot API base URL; a local Bot API server or a test double may be used. |
| `SHADOW_TELEGRAM_MAX_DOCUMENT_BYTES` | `52428800` (50 MiB) | Document limit used before falling back to signed links. |
| `SHADOW_DELIVERY_LINK_BASE_URL` | unset | HTTPS base URL of a file host that serves package files. |
| `SHADOW_DELIVERY_LINK_SECRET` | unset | HMAC secret used to sign expiring download links. |
| `SHADOW_DELIVERY_LINK_TTL_SECONDS` | `604800` (7 days) | Lifetime of a signed download link. |

The resolved mode is available as `PlatformConfig.publishing_mode`
(`"manual"` or `"autonomous"`). Everything in this document assumes
`YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=false`.

## What is guaranteed while the flag is off

- No YouTube upload, no resumable session, no thumbnail API call.
- No OAuth authorisation and no token refresh during publishing. The gate in
  `PublicationService.publish` sits **before** the credential file is read, so
  a successfully connected channel cannot reactivate uploads by itself.
- Existing YouTube credentials are not read, changed or deleted.
- Completed publications and jobs are not discarded; the production record is
  kept and stays `AWAITING_APPROVAL`, with no `youtube_video_id`.
- Production, quality control, thumbnails, narration and rendering continue
  exactly as before.
- The durable job handler `publish.publication` refuses to run and records the
  refusal instead of uploading.

## Workflow

```
research → script → narration → timeline → subtitles → thumbnails
→ render → quality control (PASS)
→ publication record (AWAITING_APPROVAL)
→ publishing package (PACKAGE_READY)
→ Telegram delivery (video, thumbnail, metadata)
→ MANUAL_PUBLICATION_PENDING
→ owner publishes by hand
→ MANUALLY_PUBLISHED (recorded with the YouTube URL)
```

`produce` runs the first six steps and, when the flag is off, continues into
package preparation and delivery in the same run. A package or delivery
failure never discards the render or the publication: the stage is recorded as
degraded and can be retried.

## Package contents

Each package is bound to exactly one channel and one project, and carries:

| Field | Source |
| --- | --- |
| Video | The rendered MP4 for that channel, with SHA-256 and byte size |
| Thumbnail | The first generated thumbnail variant, with SHA-256 and byte size |
| Title | Script title (max 96 characters) |
| Description | Script description + hashtags + source list + disclosure |
| Hashtags | Channel hashtag plus derived topic tags (max 10) |
| YouTube tags | Script tags (max 15) |
| Recommended category | `24 Entertainment` (documentary), `17 Sports` (football), `27 Education` (general); overridable per channel with `youtube_category_id` / `youtube_category_name` |
| Recommended playlist | Per-niche default; overridable with `youtube_playlist` |
| Intended channel | Channel name, slug and niche |
| Recommended publish time | Next day at 18:00 UTC by default; overridable with `recommended_publish_hour` (e.g. `"17:30"`) |
| Sources | Research documents linked to the project's script, with publisher and URI |
| Disclosures | Automatic production, allegation labelling, manual publication, no match footage for football |
| Duration / resolution | Read from the render record (e.g. `83.6s`, `1920x1080`) |
| Integrity | `video_sha256`, `thumbnail_sha256`, byte sizes |

The same information is stored in the `publishing_packages` table and rendered
as the Telegram text message, so nothing depends on chat history.

## Cloudflare delivery (R2 + Worker)

Set `SHADOW_CLOUDFLARE_PUBLISHING_URL` and
`SHADOW_CLOUDFLARE_PUBLISHING_SECRET` to hand each package to the
`shadow-files` Worker instead of posting it directly from the production host.
The Worker stores the video and thumbnail in the dedicated
`shadow-files-publishing` R2 bucket, signs time-limited download links, sends
the package to Telegram and reports the confirmed message ids back. The
Telegram bot token can then live only in Cloudflare. Without those two
variables nothing changes: delivery stays direct to the Bot API.

Full contract, endpoints and deployment steps: [Cloudflare delivery](CLOUDFLARE_PUBLISHING.md).

## Telegram delivery rules

1. The video is sent as a **document** with the title as its caption.
2. The thumbnail is sent twice: as a **photo** (inline preview) and as the
   original **document** file.
3. The complete metadata is sent as message text, split at 4096 characters.
4. Delivery is only recorded as successful when Telegram answers
   `{"ok": true}` **and** a numeric `message_id` for every part. A refusal, a
   timeout or an unreadable response leaves the package
   `TELEGRAM_DELIVERY_FAILED` with the reason.
5. The bot token is never printed, stored in the package, or included in an
   error message.
6. Each confirmed `message_id` is persisted immediately. Retrying a failed
   delivery sends only the parts Telegram has not confirmed, so a failure on
   the metadata message never re-uploads the video.

### File-size fallback

Telegram's cloud Bot API accepts documents up to 50 MiB (the limit is
configurable through `SHADOW_TELEGRAM_MAX_DOCUMENT_BYTES` for a local Bot API
server with a higher cap). If the video is larger:

- with `SHADOW_DELIVERY_LINK_BASE_URL` and `SHADOW_DELIVERY_LINK_SECRET` set,
  the package sends an HMAC-signed, expiring link
  (`<base>/delivery/<package_id>/<filename>?expires=…&signature=…`) for the
  video and thumbnail instead of the documents, and records
  `delivery_method=link` plus the links;
- without them, delivery fails explicitly with the byte size and the limit,
  and the package stays retryable. It is never reported as delivered.

The link base URL must be served by the operator (reverse proxy, static host or
an authenticated file server). Shadow Files signs the URL and enforces expiry;
it does not itself host a public download endpoint, and nothing here claims
otherwise.

## Lifecycle states

Stored in `publishing_packages.status`:

- `PRODUCTION_COMPLETE` — the render and QC are done (project status).
- `PACKAGE_PREPARING` — the package row is being assembled.
- `PACKAGE_READY` — metadata and files are complete, waiting for Telegram.
- `TELEGRAM_DELIVERY_PENDING` — a delivery attempt is in progress, or Telegram
  is not configured and the package is waiting for it.
- `TELEGRAM_DELIVERED` — Telegram confirmed every part.
- `TELEGRAM_DELIVERY_FAILED` — a part was refused or the transport failed.
- `MANUAL_PUBLICATION_PENDING` — delivery confirmed; a human must publish.
- `MANUALLY_PUBLISHED` — the owner recorded the published video URL.

Delivery confidence and publication are deliberately separate:
`MANUAL_PUBLICATION_PENDING` does **not** mean published, and
`mark-published` only changes the package record — it never writes
`published_at` or `youtube_video_id` on the `publications` row, because
Shadow Files did not observe the upload.

## Operator commands

```bash
# build a package for the latest publication of a channel
python -m shadow_platform package --channel shadow-files --action build

# build for a specific publication
python -m shadow_platform package --channel shadow-files --action build \
    --publication <PUBLICATION_ID>

# deliver or retry
python -m shadow_platform package --channel shadow-files --action deliver --package <PACKAGE_ID>
python -m shadow_platform package --channel shadow-files --action retry   --package <PACKAGE_ID>
python -m shadow_platform package --channel shadow-files --action retry   --package <PACKAGE_ID> --force

# inspect
python -m shadow_platform package --channel shadow-files --action list
python -m shadow_platform package --channel shadow-files --action status --package <PACKAGE_ID>

# after publishing by hand
python -m shadow_platform package --channel shadow-files --action mark-published \
    --package <PACKAGE_ID> --youtube-url "https://www.youtube.com/watch?v=…" --actor owner
```

Exit codes: `0` delivered/recorded, `1` pending (Telegram not configured),
`2` failed or refused (the reason is printed to stderr).

A failed delivery can also be retried through the durable queue by enqueuing a
`package.deliver` job with `{"channel": "<slug>", "package_id": "<id>"}`.

## Two-channel separation

Packages are keyed by `(channel_id, project_id)` with a database uniqueness
constraint, like publications. A package is built from the publication, render,
script and branding of its own channel:

- Shadow Files (documentary): category 24, playlist “Shadow Files —
  Investigations”, hashtag `#ShadowFiles`.
- Shadow Files Football: category 17, playlist “Shadow Files Football —
  Analysis”, hashtag `#ShadowFilesFootball`.

Retrieving a package from the other channel's scope raises an error; a project
lookup is channel-scoped. Video, thumbnail, title, description and tags are
never shared between channels.

## Verification performed

Run on the feature branch, with `YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED`
unset/false and a local Bot API double standing in for
`api.telegram.org` (`SHADOW_TELEGRAM_API_BASE`), so the transport is real HTTP
but **no message was sent to Telegram**.

| Check | Result |
| --- | --- |
| Focused manual-publishing suite (`tests/test_platform_manual_publishing.py`) | 12 tests, OK |
| Platform regression (`test_platform_foundation`, `test_platform_production`, `test_platform_youtube_connect`) | 55 tests, OK |
| Real narrated render → package → delivery (documentary) | `83.64 s`, `1920x1080`, QC PASS, package `68b78821-e232-42a5-8966-e0e810fc51ed`, `MANUAL_PUBLICATION_PENDING`, video `2,415,935 B` and thumbnail `28,909 B` uploaded as document/photo/document, metadata message confirmed |
| Real narrated render → package → delivery (football) | `48.01 s`, `1920x1080`, QC PASS, package `993e7f83-5512-40f2-8fab-b5789faee1a8`, `MANUAL_PUBLICATION_PENDING`, video `1,300,394 B` and thumbnail `21,956 B` delivered, category 17, football playlist |
| No upload while the flag is off | `publish upload` exits 2 with “Autonomous YouTube publishing is disabled…” and both publications stay `AWAITING_APPROVAL` with `youtube_video_id = NULL` |
| Gate precedes OAuth | test patches `YouTubeClient.access_token` and `.upload` to raise; neither is called |
| Flag on keeps the OAuth path | with `autonomous_publishing_enabled=True` the existing “no authorised YouTube credentials” refusal is reached again |
| Failure + retry | first attempt fails on the second part; the video is not re-sent on retry, attempts = 2, final state delivered |
| Large-file fallback | video above the configured limit is not uploaded; signed expiring link generated and verified; tampered signature rejected |
| Persistence | package status and metadata read back from a new process-equivalent connection |
| Forced delivery dedupe | a delivered package is not re-sent without `--force` |
| Cloudflare delivery path (`tests/test_platform_cloudflare_publishing.py`) | 10 tests OK: lifecycle mapping, retry without re-uploading the video, Worker refusal, unreachable blocker, channel isolation, `mark_published` never touches the publication |
| Worker unit suite (`cloudflare/shadow-files`, `node --test`) | 13 tests OK: HMAC auth and replay window, checksum and size/type validation, signed links + expiry + tamper rejection, cross-channel rejection, duplicate delivery, partial-failure retry, oversized fallback, `/v1/publish` refusal, no token leakage |
| Worker in real workerd (`scripts/workerd_smoke.py`) | 9/9 checks with a real local R2 binding and a fake Bot API: health, upload, delivery (4 Telegram calls), byte-identical signed download, expired/tampered links `403`, duplicate send `0`, football/documentary isolation, no secret in responses or logs |

## Remaining limitations

- **No real Telegram delivery has been performed.** No bot token or chat id
  was available, so confirmation was verified against a local Bot API double.
  Real delivery requires `SHADOW_TELEGRAM_BOT_TOKEN` and
  `SHADOW_TELEGRAM_CHAT_ID` and one `package --action deliver` run.
- **The Cloudflare Worker is implemented, tested in workerd and committed, but
  not deployed.** The environment has no Cloudflare credentials, so the
  production Worker still runs its previous code and the R2 delivery path is
  inactive until `npx wrangler deploy` is run with the owner's account and
  `SHADOW_WORKER_SECRET` is set.
- No public download host is provided; oversized packages need an operator-run
  host and the two link variables.
- Playlist “recommendation” is a name, not a created YouTube playlist: the
  YouTube Data API path for playlists is not implemented.
- Category and playlist recommendations are per-niche defaults, not learned.
- Manual publication is recorded, not detected: Shadow Files cannot see whether
  the owner actually published.
- TikTok, Instagram, Facebook, X and Snapchat delivery do not exist; only
  Telegram is implemented.
