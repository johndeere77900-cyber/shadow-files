# Shadow Files Platform — Architecture

## Layers

```
CLI / Dashboard / Telegram (existing)
        │
        ▼
PlatformServices  (shadow_platform/orchestrator.py)   ← one composition root
        │
  ┌─────┴──────────────┬───────────────┬──────────────┬─────────────┐
  Channels        Research/Trends   Scripting      Production     Publishing
  ChannelService  ResearchLibrary   ScriptEngine   timeline       PublicationService
  ChannelScope    TrendIntelligence               narration      YouTubeClient
  (isolation)     ContentStrategy                 subtitles      analytics ingest
        │                                          cards/render
        │                                          thumbnails
        │                                          quality
        ▼
  Durable jobs (platform_jobs)  ←→  Workers (workers, job_events)
        │
        ▼
  SQLite (legacy core schema + platform_migrations)   +   Local file storage
```

## Channel isolation

`ChannelScope` is required by every channel-owned repository method. Queries
include `channel_id = ?` in SQL, and any returned row with a foreign
`channel_id` raises `ChannelIsolationError` (`scoping.assert_in_scope`). The
unique keys that matter (`(channel_id, checksum)`, `(channel_id, project_id)`,
`(channel_id, video_id, metric, collected_at)`) make cross-channel collisions
impossible. Tests attempt cross-channel reads on documents, claims, scripts,
assets, publications and analytics.

## Database

- Legacy schema: unchanged (`database/schema.py`, version 2).
- Platform schema: `platform_migrations` table, append-only list in
  `shadow_platform/schema.py`, currently versions 1–4.
- Foreign keys are enabled per connection; WAL journal and 5s busy timeout are
  set for dashboard/worker concurrency.
- Large media lives on disk under `<storage_root>/<channel-slug>/…`; only
  metadata and checksums are relational.

## Jobs and workers

- `JobQueue.enqueue` supports idempotency keys (duplicate production/publish is
  rejected at the database level).
- `lease` uses `BEGIN IMMEDIATE` and a lease expiry, so exactly one worker gets a
  job; `recover_expired_leases` requeues or fails abandoned work and records an
  event.
- A worker registers capabilities and only leases handler kinds it can run.
- `CapabilityUnavailable` inside a handler fails the job with a precise message;
  it never triggers a paid fallback.

## Production pipeline

`Orchestrator.produce` runs, records and reports each stage:

research → script → narration → timeline → subtitles → thumbnails → render →
quality → publication request.

Every artefact is persisted (script rows, timeline spec, SRT/VTT, thumbnails,
`renders` row with the QC report), so a failed stage can be retried without
restarting the project. The publication record is only created when QC is PASS.

## Intelligence split

| Engine | Implementation | Notes |
| --- | --- | --- |
| Research | `research.py` (FTS5, dedupe, PDF/DOCX/HTML extraction, claim classifier) | offline |
| Trend | `trends.py` (recorded observations, freshness decay) | never fabricates scores |
| Strategy | `strategy.py` (ideas from trends/research, calendar with open slots) | deterministic |
| Documentary/Football structure | `scripting.STRUCTURES` | niche-specific |
| Script | `scripting.py` (claim-traceable, allegation-labelled) | no unsupported claims |
| Quality | `production/quality.py` (real file/stream/subtitle/thumbnail checks) | PASS/WARNING/FAIL |
| Growth | `analytics.GrowthIntelligence` | reports sample sizes, refuses causation |

The model registry (`models.py`) stores version, engine, evaluation history and
supports activation and rollback. No local LLM is required: scripting is a
deterministic template engine over verified claims.
