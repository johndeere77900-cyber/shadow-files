# Shadow Files

Shadow Files is a Python-based, multi-channel YouTube content production
platform. It began as a true-crime documentary agent and now operates two
independent channels — a documentary channel and a football channel — with a
shared platform underneath.

The system is designed around:

- evidence-first research with source and claim provenance
- channel isolation for identity, research, scripts, assets, publishing and analytics
- controlled story and script production with claim traceability
- native media production (timeline, narration, subtitles, cards, thumbnails, render)
- quality control against real rendered output
- human approval before publication
- local-first operation: no paid AI, voice, editing or media service is required
- manual publishing mode by default: finished videos are delivered to Telegram
  with complete YouTube metadata, and are not uploaded
- scheduled YouTube publication through the official API when explicitly
  enabled (`YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=true`)
- Telegram-based control, notifications and publishing-package delivery

## Platform (new in this branch)

The platform lives in `shadow_platform/` and is additive: the original
`app/`, `database/` and `shadow_core/` packages and all 496 existing tests are
unchanged and still pass.

```bash
python -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python -m shadow_platform init
./.venv/bin/python -m shadow_platform health
./.venv/bin/python -m shadow_platform dashboard --port 8787
```

| Area | Module |
| --- | --- |
| Channels, branding, settings, memory | `shadow_platform/channels.py` |
| Channel-scoped data access | `shadow_platform/scoping.py`, repositories |
| Versioned migrations | `shadow_platform/schema.py`, `db.py` |
| Durable queue, leases, retries | `shadow_platform/jobs.py` |
| Workers and heartbeats | `shadow_platform/workers.py` |
| Offline research library (FTS5, PDF/DOCX) | `shadow_platform/research.py` |
| Trend, strategy, script engines | `trends.py`, `strategy.py`, `scripting.py` |
| Production studio (FFmpeg/Pillow) | `shadow_platform/production/` |
| Quality control | `production/quality.py` |
| Publication gate + YouTube client | `publishing.py`, `youtube.py` |
| Manual packages + Telegram delivery | `manual_publishing.py`, `delivery.py` |
| Cloudflare package delivery (R2 + signed links) | `cloudflare/shadow-files/`, `shadow_platform/cloudflare.py` |
| Analytics and growth | `analytics.py` |
| Dashboard | `dashboard.py` |
| Capability detection | `capabilities.py` |

The long-term platform identity is **Odessa**, the autonomous media intelligence
and production platform that operates every channel (Shadow Files, Football
Odessa and future approved channels). The full vision, implemented/planned
boundaries and roadmap are in
[Odessa master architecture and roadmap](docs/ODESSA_MASTER_ARCHITECTURE.md).

Documentation:

- [Odessa master architecture and roadmap](docs/ODESSA_MASTER_ARCHITECTURE.md)
- [Manual publishing mode (Telegram packages)](docs/MANUAL_PUBLISHING.md)
- [Cloudflare delivery for publishing packages](docs/CLOUDFLARE_PUBLISHING.md)
- [YouTube OAuth setup](docs/YOUTUBE_OAUTH_SETUP.md)
- [Production demonstration](docs/PRODUCTION_DEMO.md)
- [Repository audit](docs/AUDIT.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Operations and recovery](docs/OPERATIONS.md)
- [Deployment and hardware](docs/DEPLOYMENT.md)
- [Val Town migration](docs/VATLOWN_MIGRATION.md)
- [Verification record](docs/VERIFICATION.md)

## Publication architecture

The default production publication path is **manual publishing mode**:

Shadow Files
→ completed video
→ quality report (PASS/WARNING/FAIL)
→ complete YouTube metadata package
→ Telegram delivery (video, thumbnail, title, description, hashtags, tags,
  category, playlist, intended channel, recommended time, sources, disclosures,
  duration and resolution)
→ manual publication by the owner
→ recorded as manually published

Nothing is uploaded in this mode. The video never reaches YouTube, no OAuth
flow is started and no token is refreshed while
`YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED=false` (the default). See
[Manual publishing mode](docs/MANUAL_PUBLISHING.md).

When the flag is set to `true`, the existing autonomous path is used:

Shadow Files
→ completed video
→ quality report (PASS/WARNING/FAIL)
→ complete YouTube metadata package
→ human approval by an authorised role
→ uploaded to the channel's own authorised YouTube connection

An unapproved or failing production never reaches upload. Duplicate upload of
the same project is prevented by a database constraint and an idempotent
publish path.

## Provider architecture

External services are accessed through provider interfaces rather than being
embedded in the core system. The platform detects local capabilities and
reports what is missing; it never silently substitutes a paid hosted service.

## Case lifecycle

The existing case lifecycle is unchanged:

IDEA
→ CASE_SELECTED
→ RESEARCHING
→ EVIDENCE_REVIEW
→ RESEARCH_VERIFIED
→ STORY_PLANNING
→ SCRIPT_DRAFT
→ SCRIPT_REVIEW
→ SCRIPT_APPROVED
→ SCENE_PLANNING
→ PRODUCTION
→ QC
→ HUMAN_APPROVAL
→ UPLOAD
→ SCHEDULED
→ PUBLISHED

## Testing

```bash
python -m unittest discover -s tests -v
```

496 legacy tests plus the platform suite. Media integration tests are skipped
when FFmpeg or Pillow is not installed, and the skip is reported rather than
counted as a pass.
