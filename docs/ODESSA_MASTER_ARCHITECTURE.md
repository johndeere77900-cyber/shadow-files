# Odessa — Master Architecture and Roadmap

This is the long-term architectural reference for Odessa: the autonomous media
intelligence, creative direction and production platform behind Shadow Files and
Football Odessa.

It records the full intended system **and** separates what is implemented and
verified from what is partial, planned, blocked or unverified. A class, a
configuration entry or an interface is **not** evidence that a capability works.

| Document control | Value |
| --- | --- |
| Repository | `johndeere77900-cyber/shadow-files` |
| Branch | `freebuff/5989fda8533369ac0870e99e` |
| Verified baseline commit | `8da7a023ae430fbf85f3c8d4137ac5b580bed588` |
| OAuth/publishing code commit | `29a64a4e7489fd1af0d68bee44e5f4151ae3728d` |
| Baseline test suite | 551 tests, `OK` (Python 3.12.3, Linux x86-64) |
| Production demo | [`docs/PRODUCTION_DEMO.md`](PRODUCTION_DEMO.md) — 59.84 s narrated MP4, QC PASS |
| Verification record | [`docs/VERIFICATION.md`](VERIFICATION.md) (unchanged, still current for the baseline) |

Status vocabulary used throughout:

| Status | Meaning |
| --- | --- |
| **Implemented** | Code exists and was executed successfully; evidence is recorded in a document or test. |
| **Partial** | Some of the capability works; the rest is missing or untested. |
| **Planned** | Designed here; no implementation exists. |
| **Blocked** | Implementation exists or is straightforward but cannot be verified without an external credential, account or model. |
| **Unverified** | Implemented but never executed in this environment (for example a UI never opened in a browser). |

---

## 1. Product identity

**Odessa is the platform.** It is the central autonomous media intelligence,
creative direction and production system. It owns research, strategy, scripting,
production, quality control, publishing and learning, and it serves every channel
the owner operates.

Channels are separate workspaces inside Odessa:

| Channel | Role | Internal slug | Display name |
| --- | --- | --- | --- |
| Shadow Files | Crime, investigation, mystery and documentary storytelling | `shadow-files` | Shadow Files |
| Football Odessa | Football media: analysis, history, transfers, tactical storytelling | `football` | **Football Odessa** |

Future channels are created as independent workspaces and managed by Odessa
**after explicit owner approval** (§8).

Rules of identity:

- The repository is not renamed, and Odessa is not merged into or combined with
  Football Agent or Insider Trade. Those are separate products.
- Stable slugs are internal identifiers. The `football` slug stays as-is; the
  channel's display name must become **Football Odessa**. Today the seeded
  profile still reads "Shadow Files Football" (`shadow_platform/channels.py`,
  `seed_initial_channels`), so this is a **planned** rename of the display name,
  not a completed one.
- A channel's identity (name, description, audience, palette, tone, editorial
  policy) is data, not code. Adding a channel requires no core code change —
  verified by `ChannelTests.test_new_channel_needs_no_core_code_change`.

---

## 2. Central intelligence

The intelligence layer decides *what* Odessa makes and *why*. It must never
invent observations.

| Subsystem | Status | Where | What actually works | What is missing |
| --- | --- | --- | --- | --- |
| Trend discovery and monitoring | **Partial** | `shadow_platform/trends.py` | Owner-recorded observations with topic, signal, value, source and timestamp; snapshot returns `NO_DATA` instead of a guess when nothing was recorded | No automated collection from any platform, no scheduled polling, no trend velocity model |
| Research and source acquisition | **Partial** | `shadow_platform/research.py` | Ingestion of text/Markdown and PDF (`pypdf`) documents, content hashing, duplicate detection, sentence-level claim extraction, claim classification (`VERIFIED`, `UNVERIFIED`, `ALLEGATION`, `OPINION`, `CONFLICTING`), manual reclassification, offline SQLite FTS5 search | No web crawling, no automatic source discovery, no licence verification of sources, no OCR of scanned documents |
| Audience and competitor intelligence | **Planned** | — | Nothing | No competitor tracking, no audience segment store beyond the channel's `audience` field |
| Content opportunity scoring | **Partial** | `shadow_platform/strategy.py` | `ideas` ranks topics from the channel's own recorded claims and trends | No demand, competition or monetisation weighting |
| Creative direction | **Partial** | `shadow_platform/channels.py` (branding, tone, editorial policy) | Per-channel palette, font, tone and editorial policy applied to thumbnails and production | No creative brief artefact, no visual reference library, no per-format direction |
| Editorial strategy | **Partial** | `shadow_platform/strategy.py`, `channels.py` | Channel settings (`video_format`, `target_duration_seconds`, `publishing_mode`) and editorial policy rules | No publishing calendar engine beyond the dashboard's six-slot view; no series planning |
| Story and format selection | **Partial** | `shadow_platform/scripting.py` | Deterministic documentary/football/general structures chosen from the channel's niche; empty middle sections are dropped rather than padded | No format experimentation, no duration targeting, no hook testing |
| Performance analysis and controlled learning | **Partial** | `shadow_platform/analytics.py` | Metric storage with definition, source, window; `ingest_youtube_rows` mapping; growth report with sample sizes; suggestions refuse to claim causation | No scheduled analytics collection command, no experiment assignment, no learning loop into strategy |
| Monetization intelligence | **Planned** | — | Nothing | No revenue, cost, eligibility or sponsorship model (§9) |
| Autonomous niche discovery | **Planned** | — | Nothing | No niche scoring or channel proposal pipeline (§8) |

**Honesty rule for trend intelligence.** A trend value exists only when someone
(owner or, later, a collector) recorded it with a source. There are no synthetic
scores, no interpolated series and no "confidence" that is really a guess. The
same rule governs script generation: with no claims, the script engine raises
rather than writing.

---

## 3. Shared native production studio

Production capabilities are Odessa's own workflow, orchestration, creative logic
and quality gates. Codecs, libraries and models (FFmpeg, Pillow, Piper, and later
Blender/Remotion, Whisper, image models) are the engines underneath; Odessa must
never be described as not needing them.

| Capability | Status | Implementation / engine | Notes |
| --- | --- | --- | --- |
| Scriptwriting and story construction | **Implemented** | `scripting.py` — deterministic, claim-traceable | Every sentence is linked to claims; allegations are labelled; no LLM required |
| Local voice generation and narration management | **Implemented** | `production/narration.py` + Piper (`piper-tts`) with a local `.onnx` voice | Verified in this environment: 7 non-silent WAV clips, `en_US-lessac-medium` |
| Voice processing and audio mixing | **Partial** | `production/render.py` (`_assemble_audio`) | Per-scene 48 kHz mono conversion, silence padding, concatenation. No EQ, compression, loudness normalisation, ducking or music bed |
| Video editing and rendering | **Implemented** | `production/render.py` — FFmpeg concat + H.264/AAC mux | 1920×1080, 30 fps, faststart; verified 59.84 s render |
| Image generation and image processing | **Partial** | `production/cards.py`, `thumbnails.py` (Pillow) | Composition, typography, fitting real images into frames. **No generative image model exists or is bundled** |
| Motion animation and motion graphics | **Planned** | — | No Blender/Remotion integration and no keyframe system. See §4 |
| Scene composition and visual continuity | **Partial** | `production/render.py`, `timeline.py` | One still frame per scene, per-scene headings, optional supplied image per scene. No transitions beyond hard cuts, no shot continuity model |
| Subtitle generation and synchronisation | **Implemented** | `production/subtitles.py` | SRT + WebVTT from the same timeline used to render; validation checks overlaps and drift (0.0 s drift in the demo) |
| Sound effects and music handling | **Planned** | — | No SFX or music library, no ducking, no cue sheet |
| Maps, timelines, charts and diagrams | **Planned** | — | None generated today |
| Thumbnail and promotional asset generation | **Implemented** | `production/thumbnails.py` | Two variants (`bold`, `split`), 1280×720, contrast measured from luminance |
| Video transcription and media analysis | **Blocked** | `capabilities.py` detects `whisper`/`faster-whisper` | No binary and no model installed; detection reports "not installed", and no paid transcription fallback is called |
| Production quality control | **Implemented** | `production/quality.py` | 14 checks against the real file: integrity, probe, resolution, duration drift, frame rate, black frames, narration audio, audio decode, subtitle sync, thumbnail presence/contrast/palette, script traceability, asset licences, scene completeness |

Engine policy: open-source and local engines are the default and the only
engines wired today. External providers may be added later as replaceable
adapters; they must never silently stand in for a missing local capability. The
current behaviour when an engine is missing is an explicit
`CapabilityUnavailable` and a `DEGRADED` stage — verified by rendering without a
voice model.

---

## 4. Visual storytelling

Every storytelling channel must be able to choose visuals scene by scene from:

| Visual mode | Status | Notes |
| --- | --- | --- |
| Real video footage | **Planned** | The renderer has no video-track compositing; only still frames |
| Licensed and public-domain footage | **Partial** | `production/assets.py` stores assets with kind, SHA-256, source and licence, but nothing discovers, downloads or validates footage |
| Original generated imagery | **Planned** | No local diffusion model is installed or bundled; `image.compose` capability covers composition only |
| Animated scenes | **Planned** | None |
| Motion graphics | **Planned** | None |
| Cinematic camera movement | **Planned** | No pan/zoom/keyframe support (Ken Burns is not implemented) |
| Maps and evidence timelines | **Planned** | None |
| Kinetic typography | **Planned** | Typography is static text drawn on a card |
| Documentary-style visual reconstructions | **Planned** | Depends on generated imagery and animation |

**Current reality, stated plainly.** The renderer produces one generated scene
card per scene and holds it on screen for the scene's duration. That is a static
slide sequence, **not** motion animation. Odessa does not yet "understand
narration and select appropriate visuals": the timeline carries a
`visual_direction` string from the script structure, and no visual selection
engine consumes it.

Advanced motion animation remains Phase 7 (§12) and is not claimed anywhere in
the current build.

---

## 5. Video discovery and rights

Intended pipeline (all **planned** except where noted):

1. Discover candidate footage and stills for a scene.
2. Classify each item: real footage, archive, public domain, licensed stock,
   user-supplied, generated.
3. Record provenance: URL, publisher, author, capture date, retrieval date.
4. Record the licence and its evidence (licence text or reference), not just a
   label.
5. Run copyright and reuse checks before the item enters a timeline.
6. Fall back to original visual reconstruction when footage cannot be reused.

What exists today: the asset library's `licence`/`source` fields, and the QC
check `assets.licences`, which reports `WARNING` when an asset's licence is
`UNKNOWN` and `PASS` when no external assets are used. That is a licence
*record*, not a rights *clearance system*.

**Policy:** publicly viewable media is never automatically reusable media.
Embedding, quoting, downloading and re-uploading are different acts with
different permissions. Where rights cannot be established, the answer is an
original reconstruction, not a "fair use" assumption.

---

## 6. Independent channel workspaces

Each channel owns, independently:

| Owned by the channel | Storage |
| --- | --- |
| Brand identity and visual guidelines | `channel_branding` (palette, font, tone, logo, guidelines JSON) |
| Audience profile | `channels.audience` |
| Editorial rules | `channel_settings.editorial_policy` + per-niche defaults |
| Research and evidence | `research_documents`, `research_claims`, FTS index |
| Scripts and projects | `content_projects`, `scripts`, `script_claim_links` |
| Assets and production settings | `assets` + `<storage>/<slug>/…` workspace directories |
| Publishing accounts | `credentials/<slug>/youtube.json` (one credential per channel) |
| Analytics and monetization records | `analytics_metrics` (and future revenue tables) |

Isolation is enforced in code, not by convention: every read and write goes
through `ChannelScope`, and `assert_in_scope` plus `channel_id = ?` predicates
reject cross-channel access. Cross-channel document, claim, script, asset,
publication, timeline and analytics reads are all covered by tests.

Shared engines (narration, rendering, thumbnails, quality control) are stateless
services. They receive a scope and an explicit output path inside that channel's
workspace, so sharing an engine cannot leak one channel's data into another.

---

## 7. Multi-platform publishing

| Platform | Status | Notes |
| --- | --- | --- |
| YouTube | **Partial → Blocked** | Upload, thumbnail and analytics clients are implemented; OAuth onboarding is implemented and tested against a fake Google; **no real channel has been authorised and no real upload has been executed** |
| TikTok | **Planned** | Requires TikTok Content Posting API access and app review |
| Instagram | **Planned** | Requires Instagram Graph API with a professional account |
| Facebook | **Planned** | Requires Facebook Graph API pages permissions |
| X | **Planned** | Requires X API access with write permission |
| Snapchat | **Planned** | Only where an approved publishing product supports the intended use |

Shared connector contract (to be implemented in Phase 4): authorise, refresh,
verify identity, upload or create a draft, check status, schedule, read
analytics, revoke. Each platform stays isolated behind that interface so a
platform change cannot reach into channel data.

Publishing safety, already implemented for YouTube and mandatory for every future
connector:

- Human approval is required before upload (`AWAITING_APPROVAL` → `APPROVED`);
  roles limited to owner/admin/producer.
- A missing credential fails closed with a clear message; nothing is uploaded.
- `UNIQUE(channel_id, project_id)` on `publications` plus an idempotent publish
  path prevents a duplicate upload of the same production.
- Uploads are resumable and retried; failures are recorded with the API error
  and can be retried while approved.
- Privacy is explicit per upload (`private` by default in the CLI).

Draft/assisted publishing (Odessa prepares the package, the owner posts) is a
first-class mode for platforms whose APIs do not allow direct publishing; it is
**planned** per platform, not implemented.

App review, quota and permission rules of each platform are respected. Odessa
never assumes that publishing access implies monetisation eligibility.

---

## 8. Autonomous channel creation

Future lifecycle (all **planned**):

```
discover niche
  → research demand
  → evaluate competitors
  → evaluate monetisation
  → propose channel (owner-visible proposal artefact)
  → create branding
  → develop strategy
  → prepare sample content
  → REQUEST OWNER APPROVAL
  → create workspace
  → connect authorised accounts
  → begin approved operation
```

Hard gate: **no new channel launches without explicit owner approval.** Creating
the workspace, spending money, publishing, or connecting an account are separate
permissions, not a single "create channel" button. The existing
`create-channel` command creates an empty workspace only; it does not publish,
spend or connect anything.

---

## 9. Monetization

Intended scope (**planned**, no schema exists yet): platform rewards (for example
the YouTube Partner Programme), advertising revenue, sponsorships, affiliate
opportunities, memberships/subscriptions, revenue tracking per video and channel,
production cost tracking (compute, models, storage, contractor time), and
country-specific eligibility rules.

Rules:

- Publishing API access does not grant monetisation eligibility. Eligibility is
  checked against the platform's published requirements, per country.
- Revenue is recorded as collected, with source and window, exactly like
  analytics.
- Cost is recorded per production so unit economics can be computed honestly.
- Odessa may recommend a monetisation action; it may not enrol, accept terms or
  spend money without the owner.

---

## 10. Technical architecture

| Layer | Intended role | Status |
| --- | --- | --- |
| Python | Intelligence, orchestration, production, connectors | **Implemented** (`shadow_platform/`) |
| TypeScript/React | Dashboard and connection centre | **Planned** — today's dashboard is a Python stdlib HTTP server with an inline HTML page (never opened in a browser; JSON API is verified) |
| SQLite | Local, single-machine platform state | **Implemented** (WAL, `check_same_thread=False`, busy timeout, append-only `platform_migrations` v1–4) |
| PostgreSQL / Neon | Scalable shared production database | **Planned** — `config.py` currently rejects any non-`sqlite:///` URL on purpose |
| Object storage | Media at scale (S3-compatible/R2) | **Partial** — `StorageAdapter` interface with a local filesystem adapter; no remote adapter implemented |
| FFmpeg and native media libraries | Codecs, muxing, probing | **Implemented** (bundled static FFmpeg via `imageio-ffmpeg`, or `SHADOW_FFMPEG`) |
| Blender / Remotion (or equivalent) | Advanced animation and motion graphics | **Planned** |
| Local models and open-source engines | Voice (Piper), transcription, image generation, local LLM | **Partial** — Piper implemented and verified; Whisper blocked on model; image generation and local LLM absent |
| Cloudflare | Online APIs, OAuth callbacks, webhooks, light orchestration | **Planned** — no Cloudflare binding or SDK is referenced by the code |
| Dedicated compute | Rendering and model inference | **Implemented as a process model** — `worker` process with leases; host sizing in [`docs/DEPLOYMENT.md`](DEPLOYMENT.md) |
| GitHub | Source control and implementation history | **Implemented** |

Explicit non-goal: heavy rendering and local model inference do **not** belong
inside Cloudflare Workers. Workers may host dashboards, OAuth callbacks, webhooks
and thin orchestration; rendering and inference run on dedicated compute.

Data flow:

```
research/trends ──► strategy ──► script ──► timeline ──► narration
                                              │            │
                                              ▼            ▼
                                         scene frames ──► FFmpeg render ──► QC
                                                                            │
                                              analytics ◄── publish ◄── approval gate
```

Durable queue: `platform_jobs` / `platform_job_events` with leases, heartbeat,
retry and expiry recovery. The legacy `jobs` table is untouched and unrelated.

---

## 11. Operating modes

Modes are configurable **per channel and per platform**, not globally:

| Mode | Behaviour |
| --- | --- |
| Manual | Odessa prepares assets and drafts; the owner performs every consequential action |
| Assisted | Odessa proposes and prepares; the owner approves each publication, spend and account change |
| Autonomous | Odessa acts within an approved policy: schedule, publish to approved channels, collect analytics |

Current state: every channel is effectively **assisted**. `channel_settings`
carries `publishing_mode` (default `human-approval`) and the publication gate
enforces human approval regardless of any future setting. A per-channel,
per-platform mode record with spending limits and an approval ledger is
**planned** (Phase 11).

Non-negotiable permissions in every mode: paid services, public publishing, new
channels, credential changes and spending limits require owner authorisation.
Spending limits must be enforced in code, not documented only.

---

## 12. Implementation roadmap

Each phase lists its purpose, status, dependencies and acceptance criteria.
Blockers are stated where they are real.

### Phase 1 — Verify and stabilise the current platform

**Status: Implemented.** 551 tests pass; migrations are append-only and
idempotent; legacy `app/`, `database/`, `shadow_core/` and the 496 legacy tests
are untouched; channel isolation, approval gate, duplicate prevention, lease
recovery and credential-less upload refusal are verified. Production demo:
[`docs/PRODUCTION_DEMO.md`](PRODUCTION_DEMO.md).

Acceptance: full suite green; real narrated render with QC PASS; safe failure on
every missing capability.

### Phase 2 — Complete the local production toolchain

**Status: Partial.**

| Item | Status | Dependencies | Acceptance criteria |
| --- | --- | --- | --- |
| Narration with local voices, multiple voices per channel | Partial | Piper + `.onnx` voices | Two distinct voices usable per channel; voice choice stored per channel |
| Audio mixing: loudness normalisation, music beds, ducking | Planned | FFmpeg filters, music assets with licences | Integrated loudness within ±1 LU of target across scenes; music ducks under narration |
| Transcription (Whisper) | Blocked | `faster-whisper` + model (~1 GB) | Transcript produced locally and used to refine subtitle timing |
| Subtitle burn-in option | Planned | FFmpeg `subtitles` filter | Rendered captions match SRT within one frame |
| Local image generation | Blocked | Diffusion model + GPU (6–8 GB VRAM) | Scene-specific images generated offline and recorded with provenance |
| Maps, charts, evidence timelines | Planned | Static data + Pillow/matplotlib | A map and a timeline render as scene assets |
| Sound effects library | Planned | Licensed SFX assets | SFX cue sheet applied by the timeline |

Blockers: models are not installed in this environment, and none are bundled in
the repository.

### Phase 3 — Secure YouTube authorization and publishing

**Status: Implemented, awaiting the owner's real account (Blocked on external
credentials).** `connect youtube` runs a PKCE loopback flow, stores mode-600
credentials outside Git, verifies the refresh token, reports the channel identity
when the read-only scope is granted, and supports status/disconnect. Uploads are
resumable with retry/resume; analytics requires the analytics scope and monetary
metrics require the monetary scope. Everything is tested against a local fake
Google, not against Google.

Acceptance for completion: one owner-authorised channel connected; a **private**
test upload completed and inspected; analytics rows ingested and stored; a
revoked token produces a clean failure. Blockers: owner's Google Cloud project,
OAuth client and consent — the runbook is
[`docs/YOUTUBE_OAUTH_SETUP.md`](YOUTUBE_OAUTH_SETUP.md).

### Phase 4 — Platform connector framework

**Status: Planned.** Dependencies: Phase 3 lessons. Acceptance: one shared
connector interface (authorise, refresh, identity, upload/draft, status,
schedule, analytics, revoke) with YouTube as the first implementation and no
platform conditionals leaking into orchestration.

### Phase 5 — TikTok, Instagram and Facebook

**Status: Planned.** Dependencies: Phase 4, platform app review, business
account requirements. Acceptance: each connector can create a draft or upload a
vertical adaptation, reports status, and never publishes without approval.

### Phase 6 — Remaining approved platforms

**Status: Planned.** X and Snapchat (only where an approved publishing product
supports the intended use). Acceptance: same contract, same approval gate.

### Phase 7 — Motion animation and advanced visual storytelling

**Status: Planned.** Dependencies: Blender/Remotion (or equivalent) on dedicated
compute, asset rights pipeline. Acceptance: at least one scene type with real
motion (animated map or camera move), rendered and visually verified; shot
continuity recorded in the timeline; the renderer no longer produces only static
cards.

### Phase 8 — Live trend and research acquisition

**Status: Planned.** Dependencies: platform APIs or public feeds, rate limits,
licensing. Acceptance: scheduled collection writes observations with source and
timestamp; the trend snapshot distinguishes collected data from owner-entered
data; no fabricated scores.

### Phase 9 — Audience learning and monetization

**Status: Planned.** Dependencies: Phase 3 analytics ingestion, revenue data.
Acceptance: scheduled analytics collection; format-level analysis with sample
sizes; revenue and cost records per production; eligibility tracked per country;
no causal claims from small samples.

### Phase 10 — Autonomous niche discovery and channel proposals

**Status: Planned.** Dependencies: Phases 2, 8, 9. Acceptance: Odessa produces a
channel proposal with demand, competition, monetisation and cost evidence, and
waits for owner approval before creating anything.

### Phase 11 — Approved autonomous operation

**Status: Planned.** Dependencies: Phases 4–10, approval ledger, spending limits.
Acceptance: per-channel/per-platform mode setting; autonomous publishing limited
to approved channels and schedules; spend capped in code; every autonomous action
audited and reversible.

### Phase 12 — Scale infrastructure and production workers

**Status: Planned.** Dependencies: remote storage, PostgreSQL, worker pool.
Acceptance: multiple workers across hosts with the same lease semantics; media in
object storage; database supports concurrent production; a documented capacity
test.

---

## Next actions

1. **Connect YouTube for one channel.** Follow
   [`docs/YOUTUBE_OAUTH_SETUP.md`](YOUTUBE_OAUTH_SETUP.md), run
   `python -m shadow_platform connect youtube --channel shadow-files`, then
   `--action status`. This unblocks Phase 3 verification and Phase 9.
2. **Private test upload.** After the owner confirms the account is connected,
   approve a publication and upload with `--privacy private`; inspect it on
   YouTube; do not delete it without the owner's permission.
3. **Rename the football channel's display name to "Football Odessa"** (data
   change via `update_profile`; slug stays `football`).
4. **Install the local transcription model** if subtitles must be aligned to
   real audio rather than the render timeline.
5. **Open a pull request** from `freebuff/5989fda8533369ac0870e99e` when the owner
   wants review; do not merge without authorisation.
6. **Never reset `main`** or rewrite the legacy modules; all future work stays
   additive on feature branches.

---

## Appendix A — Capability status index

| Capability | Status | Evidence |
| --- | --- | --- |
| Channel isolation | Implemented | `tests/test_platform_foundation.py` cross-channel tests |
| Append-only migrations | Implemented | Migration tests, `platform_migrations` v1–4 |
| Research ingestion + claims | Implemented | Ingest CLI run, 9 claims extracted |
| Offline search (FTS5) | Implemented | `warehouse` scoped search test |
| Deterministic scripting | Implemented | 144-word script, 6 claims linked |
| Local narration (Piper) | Implemented | 7 non-silent WAV clips, demo render |
| Timeline + subtitles | Implemented | 15 captions, 0.0 s drift |
| Scene-card rendering | Implemented | 1920×1080, 30 fps, 59.84 s MP4 |
| Thumbnail generation | Implemented | 1280×720, 17.12:1 contrast |
| Quality control | Implemented | 14/14 checks PASS |
| Approval gate + duplicate prevention | Implemented | Publication tests |
| Durable job queue + workers | Implemented | Worker-driven production test |
| YouTube OAuth onboarding | Implemented (fake-Google verified) | `tests/test_platform_youtube_connect.py` |
| Resumable YouTube upload | Implemented (fake-Google verified) | Same suite; no real upload |
| Real YouTube upload | **Blocked** | No owner credentials |
| YouTube analytics ingestion | Partial | Client + mapping exist; no scheduled collector, no real data |
| Motion animation | Planned | — |
| Generated imagery | Planned | — |
| Transcription | Blocked | No Whisper binary/model |
| Multi-platform connectors | Planned | — |
| Monetization intelligence | Planned | — |
| Autonomous operation | Planned | — |

## Appendix B — Explicit non-claims

- No public or private YouTube upload has succeeded against the real API.
- The dashboard HTML has never been opened in a browser; only the JSON API is
  verified.
- FFmpeg, Piper and Pillow are required engines; Odessa is not independent of
  them.
- Static scene cards are not motion animation.
- No generated images, no local LLM, no transcription model is installed.
- No TikTok, Instagram, Facebook, X or Snapchat connector exists.
- No revenue, cost or monetisation eligibility data exists.
