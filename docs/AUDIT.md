# Shadow Files Platform — Repository Audit (Phase 0)

Recorded before any platform code was added.

## Repository facts

| Item | Value |
| --- | --- |
| Repository | `github.com/johndeere77900-cyber/shadow-files` |
| Default branch | `main` |
| Starting branch used for this work | `freebuff/5989fda8533369ac0870e99e` |
| Starting commit | `5dc246d` (`Delete app/conversation/interpreter.py`) |
| Indexed files (excluding `.git`) | 175 |
| Language | Python 3.12, standard library only |
| Dependencies | none declared (`requirements.txt` did not exist) |
| Database | SQLite, schema version 2 (`database/schema.py`) |
| Test baseline | `python -m unittest discover -s tests` → **496 tests, OK** |
| Deployment | GitHub Actions only (`.github/workflows/phase6-tests.yml`, `shadow-files-manual.yml`) |
| Secrets in repo | none found; `.gitignore` excludes `.env`, credentials and media |

## Existing modules (as found)

| Package | Role | State found |
| --- | --- | --- |
| `shadow_core/` | config, job identity, case state machine, audit events, roles, retry policy, provider ABCs | implemented and tested |
| `database/` | SQLite connection, schema v2, forward migrations to v2, repositories for cases/jobs/audit | implemented and tested |
| `app/cases/` | case identity and repository | implemented |
| `app/commands/` | parsing → validation → authorisation → dispatch pipeline | implemented and tested |
| `app/conversation/` | intent parsing, ambiguity, context, validation | implemented and tested |
| `app/evidence/` | claims, sources, claim↔evidence links | implemented and tested |
| `app/investigation/` | investigations, sources, timelines, status, Tavily provider | implemented; Tavily is the only live external call |
| `app/production/` | productions, story, script, scenes, assets, provider interfaces | model + repository implemented; **no renderer, no real media generation** |
| `app/publishing/` | publication package, approval, scheduler bridge, YouTube protocol | workflow implemented; **no YouTube HTTP client** (protocol only) |
| `app/qualification/` | deterministic qualification checks and report | implemented and tested |
| `app/scheduler/` | schedules, recurrence, calendar, deadlines | implemented and tested |
| `app/telegram/` | router, transport, authorization, messages | implemented for Telegram Bot API transport |
| `app/main.py` | CLI entry point for one command | working, composes research only |

## Verified functional (run, not assumed)

- 496 existing tests pass on Python 3.12 with no third-party packages.
- `python -m app.main --actor-id … --role … research …` composes a real command
  pipeline; research persistence writes investigations and sources.
- SQLite migrations create schema v2 and preserve existing rows.
- Telegram transport is real HTTP to the Bot API, but requires
  `SHADOW_TELEGRAM_BOT_TOKEN` and an authorised chat id, neither of which is
  present in this environment.

## Gaps found against the target platform

1. **No channel concept at all.** Every table is global; nothing scopes data by
   channel.
2. **Interfaces without implementations.** `voice`, `image`, `video`, `storage`
   providers were ABCs only.
3. **No queue, worker or lease model.** `shadow_core.jobs.Job` was an immutable
   identifier object, not durable queue state.
4. **No renderer, TTS, subtitles, thumbnails or media QC.** `app/qualification`
   checks code contracts, not rendered artefacts.
5. **No YouTube client or analytics.** Only a `YouTubePublisher` protocol.
6. **No dashboard.**
7. **No offline research library.** Tavily (network) was the only research path.
8. **No trend, strategy, scripting, growth or model registry.**

## Val Town / Cloudflare

- The repository contains no Val Town client, webhook, deployment file, secret
  name or scheduled-job reference. Verified by searching the tree for
  `val.town`, `valtown`, `cloudflare`, `wrangler` — no matches outside this
  document.
- No Val Town account credential is available to this environment, so the
  connected account itself could not be inspected. See
  `VATLOWN_MIGRATION.md`.

## Data safety

The platform layer is additive: new tables via an independent
`platform_migrations` chain, no changes to `database/schema.py`'s
`SCHEMA_VERSION` contract, no destructive statements. The legacy `jobs` table is
left untouched; the platform queue uses `platform_jobs`.
