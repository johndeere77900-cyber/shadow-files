# Shadow Files Platform — Deployment and Hardware Assessment

## Deployment modes

| Mode | What runs | Suitable for |
| --- | --- | --- |
| Local workstation | everything, one machine | authoring, testing, small channels |
| Hybrid | online dashboard/API + dedicated production workers | reliable 24/7 operation |
| Offline | local application only; no network calls | field work, restricted networks |

The online layer (dashboard, orchestration, database) and the production layer
(rendering, local models) are separate processes. Production never runs inside a
serverless request.

## Online layer options

Cloudflare is a viable host for the dashboard/API **only if** the dashboard is
reimplemented as a Worker or the Python app is containerised elsewhere. The
platform keeps this replaceable:

- no Cloudflare SDK or binding is referenced by the code;
- `StorageAdapter` (`storage.py`) is an interface: a remote implementation can be
  added without touching callers;
- `PLATFORM` configuration is environment-variable driven;
- the YouTube and analytics clients are plain HTTP.

Concrete options, in order of least change:

1. **Small VM / VPS (recommended).** Run `dashboard` + `worker` under systemd.
   Needs only Python and the media packages. This is the only option that
   supports rendering on the same host.
2. **Container platform** (Fly.io, Railway, Render, ECS). Same containers, add a
   persistent volume for the SQLite file and storage directory.
3. **Cloudflare Workers + D1** for read-only dashboards or API front-ends, with
   production workers elsewhere. This requires reimplementing the dashboard
   against D1; it is a port, not a configuration change, and is not implemented.

Do not run FFmpeg rendering or local model inference inside a Worker: CPU time
and memory limits make it unrealistic.

## Worker host requirements

| Workload | Minimum | Recommended | Notes |
| --- | --- | --- | --- |
| Orchestration + dashboard | 1 vCPU, 512 MB RAM, 1 GB disk | 2 vCPU, 2 GB | SQLite + Python only |
| 1080p render (this repo's cards) | 2 vCPU, 2 GB RAM | 4 vCPU, 8 GB | `libx264 veryfast`; ~40 s video renders in seconds, longer content scales linearly |
| Local TTS (Piper) | 1 vCPU, 1 GB RAM, ~80 MB model | 2 vCPU, 2 GB | CPU-only, real-time or faster for medium voices |
| Local transcription (Whisper) | 4 vCPU, 8 GB RAM (small/int8) | GPU with 8 GB VRAM | CPU is workable for short clips only |
| Local image generation (Stable Diffusion) | GPU with 6–8 GB VRAM | GPU 12 GB+ | not implemented here; no model shipped |
| Local LLM (7B, quantised) | 16 GB RAM CPU (slow) | GPU 12–24 GB VRAM | not required; scripting is deterministic |

Operating systems: Linux (tested), macOS (FFmpeg/Pillow available), Windows via
WSL2 or native Python with an FFmpeg binary.

GPU is **not** required for anything this repository currently implements. Image
generation and LLM narration are not claimed: no local model is installed in
this environment and none is bundled.

## Secrets

Never commit credentials. Provide at runtime:

| Variable | Purpose |
| --- | --- |
| `SHADOW_DASHBOARD_TOKEN` | dashboard authentication |
| `SHADOW_FFMPEG` | explicit FFmpeg path (otherwise bundled/system binary) |
| `SHADOW_TTS_VOICE` | path to a local Piper `.onnx` voice |
| `SHADOW_WHISPER_MODEL` | path to a local Whisper model |
| `SHADOW_DATABASE_URL` | `sqlite:///…` database location |
| `SHADOW_STORAGE_ROOT` | media root |
| `SHADOW_OFFLINE` | `true` to disable network probing |
| `YOUTUBE_AUTONOMOUS_PUBLISHING_ENABLED` | defaults to `false`; `true` re-enables autonomous YouTube uploads for approved publications |
| `SHADOW_TELEGRAM_BOT_TOKEN` | manual publishing package delivery (secret, never logged) |
| `SHADOW_TELEGRAM_CHAT_ID` | delivery chat for publishing packages |
| `SHADOW_TELEGRAM_API_BASE` | Bot API base URL (default `https://api.telegram.org`) |
| `SHADOW_TELEGRAM_MAX_DOCUMENT_BYTES` | document limit before the signed-link fallback (default 50 MiB) |
| `SHADOW_DELIVERY_LINK_BASE_URL` | operator-run file host base URL for oversized packages |
| `SHADOW_DELIVERY_LINK_SECRET` | HMAC secret for expiring package download links (secret) |
| `SHADOW_DELIVERY_LINK_TTL_SECONDS` | signed link lifetime (default 7 days) |
| `SHADOW_CLOUDFLARE_PUBLISHING_URL` | Cloudflare Worker base URL; enables R2 + Worker delivery instead of direct Telegram |
| `SHADOW_CLOUDFLARE_PUBLISHING_SECRET` | shared HMAC secret with the Worker (secret, never logged) |
| `SHADOW_CLOUDFLARE_LINK_TTL_SECONDS` | Worker signed link lifetime (default 7 days) |
| `TAVILY_API_KEY` | existing optional research provider only |

YouTube credentials are **files**, not environment variables:
`credentials/<channel-slug>/youtube.json` with `client_id`, `client_secret`,
`refresh_token` (plus granted scopes and the channel identity). The file is
written with mode 600 and is git-ignored. Create it with the local OAuth flow —
`python -m shadow_platform connect youtube --channel <slug>` — and never by
pasting a token into a file by hand. Runbook: [`YOUTUBE_OAUTH_SETUP.md`](YOUTUBE_OAUTH_SETUP.md).
