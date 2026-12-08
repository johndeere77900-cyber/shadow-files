# Production Demonstration — Narrated Video, Rendered and Verified

This record documents one real production run of the local studio: a finished,
narrated MP4 built from an original educational script, rendered by FFmpeg, and
inspected with the platform's own quality-control pipeline.

It is **not** a report that tests pass. It is a record of an artefact that exists
and was measured.

| Item | Value |
| --- | --- |
| Date | 2026-12-08 |
| Branch | `freebuff/5989fda8533369ac0870e99e` |
| Production code | Unchanged from verified baseline `8da7a02`; this record ships in the documentation commit that follows `29a64a4` |
| Workspace | `.demo-odessa/` (git-ignored, separate database and storage) |
| Channel | `shadow-files` (documentary) |
| Project ID | `fee3e6ac-c0a6-4f35-b355-9eb2eaa1833c` |
| Publication ID | `5f1f2585-990a-4b21-bef4-f5492b974715` (status `AWAITING_APPROVAL`, then `APPROVED` for the safe-failure check; never uploaded) |
| Subject | "Northgate Signal Station: the missing logbooks" — an original, explicitly fictional educational case study |
| Output video | `.demo-odessa/data/storage/shadow-files/renders/fee3e6ac-c0a6-4f35-b355-9eb2eaa1833c/video.mp4` |
| Delivered copy | `artifacts/odessa-production-demo.mp4` (not committed; `artifacts/*.mp4` is git-ignored) |
| Thumbnail | `artifacts/odessa-production-demo-thumbnail.png` (committed evidence) |
| Still frame | `artifacts/odessa-production-demo-frame.png` (committed evidence) |

The subject is fabricated on purpose. It makes no allegation about any real person
or event and is labelled fictional in its own source text.

## Commands executed

```bash
export SHADOW_TTS_VOICE=$PWD/models/piper/en_US-lessac-medium.onnx
ROOT=.demo-odessa

./.venv/bin/python -m shadow_platform --root $ROOT init
./.venv/bin/python -m shadow_platform --root $ROOT ingest \
    --channel shadow-files --path $ROOT/source.md \
    --title "Northgate Signal Station (educational example)" \
    --publisher "Shadow Files demo workspace" --licence "original demo text, CC0"
./.venv/bin/python -m shadow_platform --root $ROOT project \
    --channel shadow-files --topic "the Northgate Signal Station logbooks"
# a script was then generated from a selected six-claim subset so the target
# duration stayed inside 45-60 s (this run: 144 words)
./.venv/bin/python -m shadow_platform --root $ROOT produce \
    --channel shadow-files --project fee3e6ac-c0a6-4f35-b355-9eb2eaa1833c
```

`produce` exited `0` with `ok: true`, `degraded: false`. No stage was skipped.

## Stage results

| Stage | Status | Detail |
| --- | --- | --- |
| research | OK | 9 claims available in the channel library |
| script | OK | script v1, 144 words, 6 claims linked to scenes |
| narration | OK | 7 scene clips via Piper |
| timeline | OK | 7 scenes, 59.835 s |
| subtitles | OK | 15 captions, 0.0 s drift, 0 overlaps, valid |
| thumbnails | OK | 2 variants (`bold`, `split`) |
| render | OK | 59.84 s, 1920×1080, audio present |
| quality | OK | overall PASS (14/14 checks) |
| publication | OK | `AWAITING_APPROVAL` (human approval required before any upload) |

## Narration evidence

| Item | Value |
| --- | --- |
| Piper binary | `/workspace/chats/5989fda8533369ac0870e99e/.venv/bin/piper` (`piper-tts`) |
| Voice model | `models/piper/en_US-lessac-medium.onnx` (63,201,294 bytes, git-ignored) |
| Voice identifier | `en_US-lessac-medium` |
| Clips | 7 WAV files, one per scene |

Each clip was read with Python's `wave` module and inspected sample by sample:

| Clip | Frames | Seconds | Peak amplitude | Non-zero samples | Silent? |
| --- | --- | --- | --- | --- | --- |
| scene-000.wav | 282,880 | 12.829 | 32767 | 277,415 | no |
| scene-001.wav | 183,808 | 8.336 | 32767 | 180,256 | no |
| scene-002.wav | 183,552 | 8.324 | 32767 | 180,884 | no |
| scene-003.wav | 109,824 | 4.981 | 32767 | 106,773 | no |
| scene-004.wav | 185,344 | 8.406 | 32767 | 181,848 | no |
| scene-005.wav | 137,216 | 6.223 | 32767 | 134,514 | no |
| scene-006.wav | 144,128 | 6.536 | 32767 | 140,869 | no |

Every clip contains real, non-silent audio. The narration is genuine local
speech synthesis, not a placeholder tone.

## Media evidence

`ffmpeg -i video.mp4`:

```
Duration: 00:00:59.84, start: 0.000000, bitrate: 220 kb/s
Stream #0:0: Video: h264 (High) (avc1), yuv420p(progressive), 1920x1080, 30 fps
Stream #0:1: Audio: aac (LC) (mp4a), 48000 Hz, mono, 152 kb/s
```

| Property | Value |
| --- | --- |
| File size | 1,648,891 bytes (1.57 MiB) |
| Resolution | 1920×1080 |
| Frame rate | 30 fps |
| Duration | 59.84 s (planned 59.835 s) |
| Video codec | H.264 High, yuv420p |
| Audio codec | AAC LC, 48 kHz, mono, 152 kb/s |
| Audio stream | Present |
| Container | MP4 with faststart |

## Subtitles

`…/renders/fee3e6ac-…/subtitles.srt` (and `.vtt`), 15 captions.

Validation result: `{"valid": true, "captions": 15, "last_caption_end": 59.835,
"timeline_duration": 59.835, "drift_seconds": 0.0, "overlaps": 0}`.

Captions are generated from the exact timeline that produced the audio, so they
cannot drift from it. They are **not** forced-aligned to the audio waveform (that
needs a local Whisper model, which is not installed). The captions were not burned
into the video; the SRT/VTT are sidecar files.

## Thumbnail

| Property | Value |
| --- | --- |
| Path | `…/thumbnails/fee3e6ac-…/thumbnail-bold.png` |
| Dimensions | 1280×720 |
| Size | 43,624 bytes |
| Contrast | 17.12:1 (minimum 4.5:1) |
| Palette distance | 0 (exact channel colours) |

## Quality control — every check

| Check | Status | Detail |
| --- | --- | --- |
| file.integrity | PASS | 1,648,891 bytes |
| video.probe | PASS | codec=h264 |
| video.resolution | PASS | 1920×1080 (minimum 1280×720) |
| video.duration | PASS | rendered 59.84 s vs planned 59.84 s (drift 0.01 s, tolerance 2.99 s) |
| video.frame_rate | PASS | 30.0 fps (timeline 30 fps) |
| frames.black_screens | PASS | no black segments detected |
| audio.narration | PASS | narration track present |
| audio.quality | PASS | audio stream decoded; loudness measurement requires a loudness model and is not claimed here |
| subtitles.sync | PASS | 15 captions, drift 0.0 s, 0 overlaps, valid |
| thumbnail.present | PASS | 1280×720 PNG |
| branding.thumbnail_contrast | PASS | 17.12:1 (minimum 4.5:1) |
| branding.palette | PASS | closest colour in palette (distance 0) |
| script.traceability | PASS | 6 claims linked to script scenes |
| assets.licences | PASS | no external assets used in this render |
| scenes.complete | PASS | 7 scenes have narration |

**Overall: PASS.** Warnings: none. Degraded stages: none.

## Visual honesty — what this video is and is not

The renderer draws **one static scene card per scene** (title, narration text,
scene index, channel branding) and holds it for the scene duration. Scene
transitions are hard cuts.

- There is **no motion animation**, no camera movement, no kinetic typography and
  no generated imagery.
- The frames are Pillow compositions; the motion comes only from the audio and the
  cuts between cards.
- The committed still frame `artifacts/odessa-production-demo-frame.png` shows
  exactly what a viewer sees for the whole scene.

Full motion animation is Phase 7 in
[`docs/ODESSA_MASTER_ARCHITECTURE.md`](ODESSA_MASTER_ARCHITECTURE.md) and is not
implemented.

## YouTube readiness and safe failure

No upload was attempted against Google.

```text
$ python -m shadow_platform --root .demo-odessa connect youtube \
      --channel shadow-files --action status
{ "connected": false, "token_refresh_ok": false, "identity_verified": false,
  "detail": "No credential file. Run: python -m shadow_platform connect youtube
             --channel shadow-files", … }
exit code 1
```

After approving the publication as `owner`, a private upload was attempted to
prove the credential gate fails closed:

```text
$ python -m shadow_platform --root .demo-odessa publish upload \
      --channel shadow-files --publication 5f1f2585-… --privacy private
This channel has no authorised YouTube credentials. Run
`python -m shadow_platform connect youtube --channel shadow-files`
(see docs/YOUTUBE_OAUTH_SETUP.md) so …/youtube.json exists, then retry.
exit code 2
```

No network call to YouTube was made and no duplicate publication record was
created. The next external test must be a **private** upload, after the owner
connects the account per [`docs/YOUTUBE_OAUTH_SETUP.md`](YOUTUBE_OAUTH_SETUP.md),
and must not be deleted without the owner's permission.

## Verification suite at this commit

```text
$ ./.venv/bin/python -m unittest discover -s tests
Ran 551 tests in 78.081s
OK
```

`SHADOW_TTS_VOICE` was set so the narrated integration tests ran rather than
skipping. The 16 new OAuth/upload tests run against a local fake Google server;
they do not contact Google.

## Reproducing

```bash
cd /workspace/chats/5989fda8533369ac0870e99e
export SHADOW_TTS_VOICE=$PWD/models/piper/en_US-lessac-medium.onnx
# a fresh workspace keeps user data untouched
./.venv/bin/python -m shadow_platform --root .demo-odessa init
```

The demo workspace, its database and its media are git-ignored. The delivered MP4
copy is `artifacts/odessa-production-demo.mp4`; media files are intentionally not
committed to Git.
