# Shadow Files Platform — Verification Record

Environment: this workspace, Python 3.12.3, Linux x86-64, 2026-12-07/08.
Dependencies installed locally from `requirements.txt` plus `piper-tts` and the
`en_US-lessac-medium` voice for the narration check.

## Test runs

| Command | Result |
| --- | --- |
| `python -m unittest discover -s tests` (legacy suite only) | 496 tests, **OK** |
| `python -m unittest discover -s tests` after platform work | **535 tests, OK**; with no FFmpeg/Pillow the run reports `OK (skipped=4)` |
| `./.venv/bin/python -m unittest tests.test_platform_foundation` | 34 tests, **OK** with media toolchain installed |
| `./.venv/bin/python -m unittest tests.test_platform_production` | 5 tests, **OK** including narrated render and worker-driven production |

The legacy 496 tests are unchanged. The platform suite exercises real SQLite
databases, real FTS5 indexes, real file storage and, when the toolchain exists,
a real FFmpeg render.

## Executed checks (observed, not assumed)

| Check | Evidence |
| --- | --- |
| Platform migrations idempotent, legacy rows preserved | `MigrationTests`: version reaches 4 twice; existing `cases` row survives |
| Two initial channels, independent branding | `ChannelTests`, seeded `shadow-files` + `football`, different palettes |
| New channel without core code change | `ChannelTests.test_new_channel_needs_no_core_code_change` |
| Channel lifecycle suspend/resume/archive/restore | `ChannelTests.test_lifecycle_and_operational_guard` |
| Cross-channel research isolation | document/claim/script/asset/publication/analytics cross-reads all rejected |
| Offline full-text search is channel-scoped | `warehouse` hits only in the documentary channel |
| Duplicate document detection | second identical ingest returns `created=False` |
| Claim classification + manual reclassification | ALLEGATION/OPINION/VERIFIED extracted; CONFLICTING set manually |
| Trend engine refuses to invent data | `NO_DATA` when no observations; provenance required |
| Script refuses unsupported facts | generation raises when no claims exist |
| Script traceability | claims linked to scenes, `supported=True`, allegations labelled "It has been alleged" |
| Job idempotency, retry, exhaustion | `JobQueueTests` |
| Lease expiry recovery | expired lease requeued, worker cleared |
| Worker capability gap | job FAILED with "capability unavailable", no fallback call |
| Queue works with no workers online | job stays QUEUED, `workers.online()` empty |
| Publication blocked before QC | request raises when render missing/QC not PASS |
| Approval role enforcement | `viewer` rejected, `owner` accepted |
| Duplicate publication prevented | second request returns the same publication id |
| Upload refused without credentials | `PublicationError: … no authorised YouTube credentials` |
| Analytics definitions and isolation | unknown metric rejected; metrics not readable cross-channel |
| Model activation and rollback | version 2 activated, rollback restores version 1 |
| Storage traversal rejected | `../escape.txt` raises `StorageError` |
| Dashboard auth | 401 without token, 200 with token |
| Dashboard channel creation + overview | 201 on POST, overview reflects the new channel |

## Media verification (actually executed)

Run with FFmpeg (bundled static build), Pillow and piper installed:

- Documentary channel: 5 scenes, real narration clips
  (scene-000.wav 169,216 frames), rendered **1920x1080, 30.43 s**, audio stream
  present, **QC PASS** (all checks PASS, including black-frame detection,
  resolution, duration drift, subtitle sync, thumbnail contrast 17.1:1 and script
  traceability).
- Football channel: same pipeline, render 1920x1080 with audio, QC PASS.
- Without a voice model the narration stage reports **DEGRADED** and the render
  is silent (still QC PASS with a warning), which proves the pipeline does not
  silently substitute a paid voice service.
- A deliberately corrupt file is detected: `file.integrity FAIL`,
  `video.probe FAIL`, overall **FAIL**, and no publication record is created.

## Blocked / not executed

| Item | Why | What is required |
| --- | --- | --- |
| YouTube upload | no authorised channel credentials exist for this environment | `credentials/<slug>/youtube.json` with OAuth client id/secret/refresh token; then `publish upload` |
| YouTube analytics collection | same | same credentials with `yt-analytics.readonly` scope |
| Whisper transcription | model not installed here | `pip install faster-whisper` + `SHADOW_WHISPER_MODEL` |
| Local image generation | no diffusion model installed; hardware unknown here | a supported model + GPU/CPU capacity (see `DEPLOYMENT.md`) |
| Local LLM scripting | intentionally not required; no local model bundled | optional: register one in the model registry |
| Val Town account inventory | no account access | owner exports Vals/secrets/schedules (see `VATLOWN_MIGRATION.md`) |
| Dashboard in a browser | only HTTP endpoints exercised | open `python -m shadow_platform dashboard` and click through |
| Playlists / multi-language / speaker diarization | not implemented in this phase | follow-up work |

## CLI verification (executed)

```
python -m shadow_platform --root /tmp/sfcli init        → exit 0, channels created
python -m shadow_platform ingest … --title "Case file" → 4 claims (3 VERIFIED, 1 ALLEGATION)
python -m shadow_platform project …                    → project id returned
python -m shadow_platform produce …                    → exit 0, ok=True, degraded=False
python -m shadow_platform health                       → 2 channels, storage reported
```

Produce output: all nine stages OK, QC PASS, render 1920x1080, 31.17 s, audio present,
publication created in `AWAITING_APPROVAL`.

## Claims this record does **not** make

- No claim that YouTube publishing or analytics works: neither was executed.
- No claim that image generation or LLM inference works offline: no such model is
  installed or bundled.
- No claim that the dashboard UI renders correctly in a browser: only its HTTP
  API was tested.
