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
4. The preflight runs. It fails if the channel still has no claims.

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
| Editorial corrections (`set_claim_type`) | Runner SQLite only | **No** |
| Ingestion audit history | Runner SQLite `platform_audit` | **No** |
| Channel state, projects, packages | Runner SQLite | No |

A cache can be evicted and a runner is discarded after the job. When the cache
is gone, the next run rebuilds the same documents and the same claims from the
repository, because the classifier is deterministic. A correction an editor made
only in SQLite (a promoted `VERIFIED`, a manual `OUTDATED`) is lost at that
point. Version-controlled sources stay recoverable in every case.

Durable shared storage is therefore required before corrections and audit
history can be trusted across runs. The smallest compatible option is to keep
the repository as the source of truth and commit editorial overrides as review
files, for example `research/reviews/<channel-slug>/claims.json` holding
`{checksum, statement, claim_type, notes, reviewer, reviewed_at}`. Ingestion
would apply the override after extraction. This needs no new infrastructure or
credentials; it needs a reviewed pull request for every correction. An external
database (for example Postgres) would give live editing, but it needs a
migration, a secret and an authorization decision, so it is not introduced here.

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
