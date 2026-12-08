# Shadow Files Platform — Operations, Recovery and Backup

## Bootstrapping

```bash
python -m venv .venv
./.venv/bin/pip install -r requirements.txt      # local media engines (optional)
./.venv/bin/python -m shadow_platform init       # database + two channel profiles
./.venv/bin/python -m shadow_platform capabilities
```

`init` is idempotent. Existing `cases`, `evidence`, `claims`, `sources`, `jobs`
and `audit_events` rows are preserved.

## Typical run (offline)

```bash
# 1. research — text, markdown, HTML, PDF (pypdf) or DOCX
python -m shadow_platform ingest --channel shadow-files --path case-notes.pdf \
    --title "Case notes" --publisher "Court archive" --licence "public record"

# 2. plan
python -m shadow_platform trends --channel shadow-files        # recorded signals only
python -m shadow_platform ideas --channel shadow-files
python -m shadow_platform project --channel shadow-files --topic "Warehouse fire"

# 3. produce (renders with local ffmpeg; narration needs a local Piper voice)
python -m shadow_platform produce --channel shadow-files --project <PROJECT_ID>

# 4. manual publishing mode (default): the run already built and delivered the
#    package. List, resend or record the manual result:
python -m shadow_platform package --channel shadow-files --action list
python -m shadow_platform package --channel shadow-files --action retry --package <PACKAGE_ID>
python -m shadow_platform package --channel shadow-files --action mark-published \
    --package <PACKAGE_ID> --youtube-url "https://www.youtube.com/watch?v=..."

# 5. autonomous publishing only when explicitly enabled and approved
#    (YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=true)
python -m shadow_platform publish approve --channel shadow-files --publication <ID> --role owner
python -m shadow_platform publish upload  --channel shadow-files --publication <ID> --privacy private
```

## Manual publishing mode

`YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED` defaults to `false`. In that mode a
completed, QC-passed production is packaged per channel and delivered to
Telegram; nothing is uploaded and no OAuth token is refreshed. Telegram needs
`SHADOW_TELEGRAM_BOT_TOKEN` and `SHADOW_TELEGRAM_CHAT_ID`. Full details, package
contents, retries and the large-file link fallback:
[`MANUAL_PUBLISHING.md`](MANUAL_PUBLISHING.md).

## Connecting a channel to YouTube (once per channel)

```bash
python -m shadow_platform connect youtube --channel shadow-files --identity-scope
python -m shadow_platform connect youtube --channel shadow-files --action status
```

Credentials are written to `credentials/<slug>/youtube.json` (mode 600,
git-ignored). See [`YOUTUBE_OAUTH_SETUP.md`](YOUTUBE_OAUTH_SETUP.md).

## Dashboard

```bash
export SHADOW_DASHBOARD_TOKEN="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')"
python -m shadow_platform dashboard --host 127.0.0.1 --port 8787
```

The dashboard refuses to bind a non-loopback address without
`SHADOW_DASHBOARD_TOKEN`. Requests must send `X-Shadow-Token` (or
`Authorization: Bearer`). The UI stores the token in `sessionStorage` only.

## Workers

```bash
# one pass (useful in cron), or a long-running loop
python -m shadow_platform worker --worker-id prod-1 --once
python -m shadow_platform worker --worker-id prod-1 --poll-seconds 5
```

Multiple workers can run against the same database. Workers coordinate through
leases; a worker that dies mid-job has its lease reclaimed automatically after
the lease expires.

## Failure recovery

| Failure | Behaviour | Recovery |
| --- | --- | --- |
| Worker dies mid-job | lease expires; job requeued (or failed once attempts are exhausted); `lease_expired_*` event recorded | start another worker; job resumes |
| Render fails | stage marked FAILED, project status `PRODUCTION_FAILED`, no publication record | fix capability/asset, rerun `produce` |
| QC fails | no publication record; project `QC_FAILED` | read the check detail, correct, rerun |
| Publish fails | publication `FAILED` with the API error; retry allowed while approved | retry `publish upload` |
| Autonomous publishing disabled | `publish upload` and the `publish.publication` job refuse before any credential or network use; the publication stays `AWAITING_APPROVAL` | use the Telegram package, or enable the flag deliberately |
| Package build fails | production and publication are kept; the `package` stage is degraded with the reason | fix the cause (usually a missing render file), run `package --action build` |
| Telegram delivery fails | package `TELEGRAM_DELIVERY_FAILED` with the reason; every confirmed part is kept | `package --action retry --package <ID>`; only missing parts are resent |
| Telegram not configured | package `TELEGRAM_DELIVERY_PENDING`, nothing sent | set the bot token/chat id, then retry |
| Video above the Telegram limit | delivery fails explicitly unless a signed link provider is configured | configure `SHADOW_DELIVERY_LINK_BASE_URL`/`SHADOW_DELIVERY_LINK_SECRET`, then retry |
| Cloudflare Worker unreachable | package `TELEGRAM_DELIVERY_FAILED` with `Cloudflare Worker at … is unreachable … kept for retry`; render and publication are untouched | restore the Worker/URL, then `package --action retry --package <ID>` |
| Cloudflare secret rejected | package `TELEGRAM_DELIVERY_FAILED` naming `HTTP 401` only; the secret is never logged | make `SHADOW_CLOUDFLARE_PUBLISHING_SECRET` equal the Worker's `SHADOW_WORKER_SECRET`, then retry |
| Cloudflare upload rejected | `TELEGRAM_DELIVERY_FAILED` with `checksum_mismatch`/`file_too_large`/`unsupported_content_type` | fix the file or raise `MAX_UPLOAD_BYTES` on the Worker, then retry |
| Duplicate publish attempt | blocked by `UNIQUE(channel_id, project_id)` and the idempotent publish path | none needed |
| Database migration interrupted | each migration commits separately; `platform_migrations` records only applied versions | rerun; already-applied versions skip |

## Backup / restore

SQLite is the only stateful service besides the media directory.

```bash
sqlite3 shadow_files.db ".backup 'backup-$(date +%F).db'"
tar czf storage-$(date +%F).tar.gz data/storage
```

Restore by replacing the database and storage directory while no worker is
running. Verify with `python -m shadow_platform health`.

## Health checks

- `python -m shadow_platform health` — channels, job counts, workers, storage,
  capability flags.
- `GET /api/health` — same data as JSON.
- `platform_job_events` is the job history; `platform_audit` is the action audit
  trail (channel actions, production, publication).
