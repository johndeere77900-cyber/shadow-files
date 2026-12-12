# Research ingestion

Production needs real, attributed research before it renders. A GitHub Actions
runner starts empty, so the research library must be filled from a durable
source, not from a cache that can be evicted.

## Where approved research lives

Approved sources are version-controlled Markdown files:

```
research/sources/<channel-slug>/<source>.md
```

Each file has a front-matter block and a body of factual, attributed sentences:

```markdown
---
title: Somerton Man — discovery, suitcase and the Tamam Shud slip
uri: https://www.abc.net.au/news/2021-05-19/six-clues-.../100148922
publisher: ABC News (Australian Broadcasting Corporation)
published_at: 2021-05-19
retrieved_at: 2026-12-12
licence: Quoted factual excerpts for news reporting; full article remains the publisher's copyright
---

According to ABC News, the fully clothed body of a man was found against the
seawall on Somerton Beach, south of Adelaide, on the morning of 1 December 1948.
```

Required front matter: `title`, `uri`, `publisher`, `retrieved_at`, `licence`.
`published_at` is optional. `uri` must be an `http(s)` URL. `licence` must state
the access or reuse terms; `UNKNOWN` is rejected. The body must be at least 200
characters, so a placeholder cannot stand in for a source.

## What happens on a production run

1. The runner resolves the channel from the durable request (fail closed).
2. `shadow_platform.research_ingestion.ingest_channel` loads only that channel's
   directory and stores each source as a research document.
3. Claims are extracted from each document by the deterministic classifier in
   `shadow_platform/research.py`.
4. `shadow_platform.editorial_overrides` reconciles removed overrides and
   applies that channel's current review file.
5. The preflight runs. It fails if the channel still has no claims.

Ingestion is idempotent: the document checksum is unique per channel and a claim
statement is stored once per document, so a repeated run adds nothing. A source
that changes gets a new checksum and a new document; the old one stays for
provenance.

## What survives between separate runs

The SQLite library on an Actions runner is **not** durable storage. Only these
data survive by design:

| Data | Where it lives | Survives a lost runner? |
| --- | --- | --- |
| Approved sources and their revisions | Git, `research/sources/<channel>/` | Yes |
| Claims and classifications | Runner SQLite (restored from the `actions/cache` entry) | No, but they are re-derived |
| Editorial corrections | Git, `research/reviews/<channel>/claims.json` | Yes |
| Ingestion audit history | Runner SQLite `platform_audit` | No |
| Channel state, projects, packages | Runner SQLite | No |

A cache can be evicted and a runner is discarded after the job. When the cache
is gone, the next run rebuilds the same documents and the same claims from the
repository, because the classifier is deterministic. A correction typed only
into SQLite with `set_claim_type` is lost at that point. A correction committed
to a review file is applied again on every run.

## Editorial overrides

Reviewed corrections live in Git:

```
research/reviews/<channel-slug>/claims.json
```

```json
{
  "schema_version": 1,
  "channel": "shadow-files",
  "overrides": [
    {
      "override_id": "somerton-cause-of-death-is-reported-speech",
      "document_slug": "somerton-man-discovery",
      "source_uri": "https://www.abc.net.au/news/...",
      "source_sha256": "cc589d...c07ddf",
      "claim_sha256": "8b0daa...f0b3",
      "statement_excerpt": "They agreed the death was probably caused by poison...",
      "previous_claim_type": "OPINION",
      "claim_type": "UNVERIFIED",
      "rationale": "The sentence reports what the inquest witnesses agreed...",
      "reviewer": "Shadow Files editorial desk (project maintainer role)",
      "reviewed_at": "2026-12-12",
      "supporting_evidence": ["https://www.abc.net.au/news/..."]
    }
  ]
}
```

Why the identifiers look like this:

- `document_slug` is the source file name (`somerton-man-discovery`), not a
  `document_id`. Document and claim ids are random UUIDs, so they are different
  in every fresh database and cannot identify a claim across runs.
- `source_sha256` is the SHA-256 of the source body, with no channel id mixed
  in. The stored document checksum includes the channel id, so it also changes
  on a fresh database.
- `claim_sha256` is the SHA-256 of the claim statement with whitespace
  collapsed. The statement text is stable because extraction is deterministic.

Ingestion loads and validates the whole review file first and fails the run on
a malformed file. Then it reconciles, then it applies, in the channel named by
the file and the directory.

### Revocation and reconciliation

The current review file is the authority for active corrections. On every
ingestion, after extraction and supersession, ingestion lists the claims in the
channel that still carry an `override_id`. A claim whose override id is no
longer listed in the file is restored to its extracted classification
(`original_claim_type`), its `override_id` is cleared, and a revocation event is
written to the platform audit log with the override id, both claim types, the
review file path and the actor that ran the reconciliation.

This happens in the same SQLite database. It does not wait for a fresh runner,
and it also covers an empty `overrides` list and a missing review file. A
repeated ingestion does not revoke the same override twice.

Restoration is refused, and the claim is marked for review in the report and the
audit log, when:

- the claim's source document is gone from the channel, withdrawn or
  superseded (its claims stay `OUTDATED` until the source returns);
- the source document is not an approved repository source;
- the claim has no recorded extracted classification.

Nothing is deleted. `original_claim_type` stays on the claim, claims and audit
rows remain, and the revoked override id is written into the claim notes and
the audit event. A malformed review file raises before any claim is changed, so
an unreadable file can never silently revoke or apply a correction.

A record whose
document is missing or withdrawn, whose source checksum changed, whose
statement digest matches no claim, or whose `previous_claim_type` no longer
matches the classifier is reported **stale** and is not applied. Stale records
stay in Git; they are never deleted to make a run quiet.

A `VERIFIED` override must carry `supporting_evidence` and an explicit
`approval` object (`approved_by`, `approved_at`), so an unsupported claim is
never promoted silently. The classifier itself is not changed. Its original
result is kept in `research_claims.original_claim_type` and the review id in
`override_id`, so the database can always show extracted type versus reviewed
type. Every application and every stale record is written to the platform
audit log.

Ad-hoc `set_claim_type` remains available for a live dashboard correction, but a
correction that must survive a lost runner belongs in a review file and a
reviewed pull request. An external database (for example Postgres) would give
live shared editing, but it needs a migration, a secret and an authorization
decision, so it is not introduced here.

## Source updates and removals

A changed source body gets a new checksum and a new document; the old document
keeps its text and provenance. A source removed from the repository, or
replaced, is not deleted. Ingestion marks its document `superseded_at` and moves
its claims to `OUTDATED`, so production stops speaking them. If the same source
returns unchanged, the document is reinstated and its claims are classified
again. A manual `OUTDATED` decision that carries notes is never overwritten.

## Editorial rules

- Every claim links to a document with a URI, publisher and retrieval date.
- The classifier decides the claim type from the sentence. An allegation stays
  `ALLEGATION`; a negated statement ("no published report exists", "remains
  unconfirmed") is not promoted to `VERIFIED`.
- Nothing is fetched, rewritten or invented at run time. A channel with no
  approved sources fails closed.
- Do not add a source to satisfy the preflight. Add it because it is real,
  attributable and licensed for this use.

## Commands

```bash
# ingest every channel that has a source directory
python -m shadow_platform ingest-approved

# ingest one channel
python -m shadow_platform ingest-approved --channel football

# inspect the result
python -m shadow_platform claims --channel football
```
