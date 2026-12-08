# Val Town Dependency Inventory and Migration

## What was inspected

- Full repository tree (175 files) on branch `freebuff/5989fda8533369ac0870e99e`
  at `5dc246d`.
- Search for `val.town`, `valtown`, `VALTOWN`, `@std/`, Val Town HTTP patterns,
  and deployment files: **no matches**. Shadow Files has no Val Town client,
  webhook, scheduled task, email workflow, endpoint, or environment reference in
  its source.
- Deployment configuration in the repository is GitHub Actions only:
  - `.github/workflows/phase6-tests.yml` — runs the test suite.
  - `.github/workflows/shadow-files-manual.yml` — manual/repository_dispatch
    runner for one research command, with `TAVILY_API_KEY`,
    `SHADOW_CALLBACK_SECRET`, `JOB_ID` and `CALLBACK_URL`.

## What could not be inspected

The **connected Val Town account itself** was not inspectable: this environment
has no Val Town session, API token or authorisation. Therefore the following
remain unverified and must be checked by the account owner before 2027-01-10:

| Item | Status |
| --- | --- |
| Vals and their source | not inspected (no account access) |
| Secrets / env vars stored in Val Town | not inspected |
| Stored data (blobs/SQL) | not inspected |
| Scheduled tasks | not inspected |
| HTTP endpoints / webhooks | not inspected |
| Email workflows | not inspected |
| Email/Val Town → GitHub dispatch triggers | possibly related to `repository_dispatch: shadow_command`; cannot be confirmed without account access |

## Mapping to platform replacements (ready)

| Val Town function (if present) | Shadow Files replacement | State |
| --- | --- | --- |
| Cron/dispatch to run research | `shadow_platform worker` + `research.ingest` job; or keep the GitHub Action | implemented |
| HTTP endpoint for a research command | dashboard `POST /api/projects` / `POST /api/run`, or the existing CLI | implemented |
| Stored research notes | `research_documents` (+ file storage) | implemented |
| Telegram relay | existing `app/telegram` transport | implemented (needs token) |
| Persistent key/value | SQLite + `channel_settings` / `channel_memory` | implemented |

## Migration procedure (once account access exists)

1. Export each Val: source, environment variable **names** (not values), stored
   blobs/data, and its schedule.
2. Map every Val to a row above; if a Val has no replacement, implement it before
   deleting anything.
3. Copy data into the research library or channel memory; record checksums.
4. Disable schedules, run both systems in parallel for one cycle, compare
   outputs.
5. Remove Val Town only after the GitHub Action or local worker has produced
   equivalent results.
6. Rollback: keep the Val Town export and re-enable the schedule; Shadow Files
   data is additive and does not need reverting.

## Current assessment

No Val Town dependency was found in the repository, so there is nothing in the
codebase to migrate. Any remaining dependency would live entirely inside the Val
Town account, which could not be inspected here.
